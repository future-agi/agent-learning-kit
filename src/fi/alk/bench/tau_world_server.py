"""Narrow AgentWorldFacade and Dual-Door HTTP/MCP server for τ-bench & τ²-bench worlds.

Enforces strict trust-boundary isolation between the untrusted agent and the controller:
- **AgentWorldFacade**: exposes ONLY ``list_tools()``, ``call_tool(name, arguments)``, and
  ``step_respond(text)`` via bound closures (ZERO access to ``_verifier_tasks``,
  ``expected_ground_truth()``, ``reset()``, ``finalize()``, ``user_simulator_brief()``,
  or ``user:*`` tools).
- **TauWorldToolServer** (loopback-only + bounded 1 MiB request body cap):
  * **Agent Door** (``base_url`` / ``agent_base_url``): ``GET /health``, ``GET /tools``
    (assistant tools only), ``POST /tools/<assistant_tool>`` (rejects ``user:*`` and any
    ``requestor`` field), ``POST /respond``, and ``POST /mcp`` (assistant tools only).
    NEVER exposes ``/reset``, ``/finalize``, or ``/user/*``.
  * **Private Controller Door** (``controller_base_url``, separate ephemeral localhost port +
    mandatory ``Authorization: Bearer <controller_token>``): ``GET /health``, ``POST /reset``,
    ``POST /finalize``, ``GET /user/tools``, ``POST /user/tools/<name>``, and
    ``GET /user/brief/<task_id>``.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
import urllib.parse
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ._errors import BenchError

MAX_REQUEST_BODY_BYTES = 1_048_576  # 1 MiB HTTP request body cap
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class _PayloadTooLargeError(Exception):
    pass


class _BadRequestError(Exception):
    pass


class AgentWorldFacade:
    """Narrow, closure-isolated least-privilege facade handed to untrusted ``agent_driver`` callables.

    Stores NO ``_runner`` attribute on the facade object. Exposes ONLY assistant-safe
    metadata and ``list_tools()``, ``call_tool(tool_name, arguments)``,
    ``record_agent_message(content)``, and ``step_respond(content)`` with zero access
    to held-out verifier ground truth, user-simulator briefs, ``reset()``, ``finalize()``,
    or ``user:*`` tools.
    """

    __slots__ = (
        "_domain",
        "_benchmark_id",
        "_world_runtime",
        "_wiki",
        "_policy",
        "_rules",
        "_max_turns",
        "_list_tools_fn",
        "_call_tool_fn",
        "_record_msg_fn",
        "_step_respond_fn",
    )

    def __init__(self, runner: Any) -> None:
        is_tau2 = hasattr(runner, "list_agent_tools")
        self._domain = str(getattr(runner, "domain", "") or "")
        self._benchmark_id = str(getattr(runner, "benchmark_id", "") or "")
        self._world_runtime = str(getattr(runner, "world_runtime", "") or "")
        raw_policy = getattr(runner, "policy", None)
        raw_wiki = getattr(runner, "wiki", None)
        if is_tau2:
            self._wiki = str(raw_policy or "")
            self._policy = str(raw_policy or "")
            self._rules: tuple[str, ...] = ()
        else:
            self._wiki = str(raw_wiki if raw_wiki is not None else (raw_policy or ""))
            self._policy = str(
                raw_policy if raw_policy is not None else (raw_wiki or "")
            )
            raw_rules = getattr(runner, "rules", ())
            self._rules = tuple(str(r) for r in (raw_rules or ()))
        self._max_turns = getattr(runner, "_max_turns", None)

        def _list_tools() -> list[dict[str, Any]]:
            if is_tau2:
                return runner.list_agent_tools()
            return runner.list_tools()

        def _call_tool(
            tool_name: str,
            arguments: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            if tool_name.startswith("user:"):
                raise BenchError(
                    f"agent facade refuses user-simulator tool {tool_name!r}"
                )
            if isinstance(arguments, Mapping) and "requestor" in arguments:
                raise BenchError(
                    "agent facade refuses requestor parameter on assistant channel"
                )
            if is_tau2:
                return runner.call_agent_tool(tool_name, arguments)
            return runner.call_tool(tool_name, arguments)

        def _record_msg(content: str) -> None:
            runner.record_agent_message(content)

        def _step_respond(content: str) -> dict[str, Any]:
            return runner.step_respond(content)

        self._list_tools_fn = _list_tools
        self._call_tool_fn = _call_tool
        self._record_msg_fn = _record_msg
        self._step_respond_fn = _step_respond

    @property
    def domain(self) -> str:
        return self._domain

    @property
    def benchmark_id(self) -> str:
        return self._benchmark_id

    @property
    def world_runtime(self) -> str:
        return self._world_runtime

    @property
    def wiki(self) -> str:
        return self._wiki

    @property
    def policy(self) -> str:
        return self._policy

    @property
    def rules(self) -> tuple[str, ...]:
        return self._rules

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    def list_tools(self) -> list[dict[str, Any]]:
        """Return assistant-only OpenAI tool definitions (never includes ``user:*`` tools)."""
        return self._list_tools_fn()

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an assistant-only tool (rejects ``user:*`` tools and accepts no ``requestor``)."""
        return self._call_tool_fn(tool_name, arguments)

    def record_agent_message(self, content: str) -> None:
        """Record an assistant text response without advancing turn state."""
        self._record_msg_fn(content)

    def step_respond(self, content: str) -> dict[str, Any]:
        """Record an assistant text response turn."""
        return self._step_respond_fn(content)


class TauWorldToolServer:
    """Two-door loopback-only localhost server separating the Agent Door from the Controller Door."""

    def __init__(
        self,
        runner: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        controller_port: int = 0,
        controller_token: str | None = None,
        max_request_body_bytes: int = MAX_REQUEST_BODY_BYTES,
    ) -> None:
        if host.strip().lower() not in _LOOPBACK_HOSTS:
            raise BenchError(
                f"TauWorldToolServer must bind to a loopback host "
                f"({sorted(_LOOPBACK_HOSTS)}), got {host!r}"
            )
        self._runner = runner
        self._host = host.strip()
        self._port = port
        self._controller_port = controller_port
        self._controller_token = controller_token or secrets.token_urlsafe(32)
        self._max_body_bytes = max_request_body_bytes
        self._lock = threading.Lock()
        self._agent_httpd: ThreadingHTTPServer | None = None
        self._controller_httpd: ThreadingHTTPServer | None = None
        self._agent_thread: threading.Thread | None = None
        self._controller_thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        if self._agent_httpd is None:
            raise BenchError("TauWorldToolServer is not running")
        return str(self._agent_httpd.server_address[0])

    @property
    def port(self) -> int:
        if self._agent_httpd is None:
            raise BenchError("TauWorldToolServer is not running")
        return int(self._agent_httpd.server_address[1])

    @property
    def agent_base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def base_url(self) -> str:
        return self.agent_base_url

    @property
    def url(self) -> str:
        return self.agent_base_url

    @property
    def controller_port(self) -> int:
        if self._controller_httpd is None:
            raise BenchError("TauWorldToolServer is not running")
        return int(self._controller_httpd.server_address[1])

    @property
    def controller_base_url(self) -> str:
        if self._controller_httpd is None:
            raise BenchError("TauWorldToolServer is not running")
        c_host = str(self._controller_httpd.server_address[0])
        return f"http://{c_host}:{self.controller_port}"

    @property
    def controller_token(self) -> str:
        return self._controller_token

    def start(self) -> TauWorldToolServer:
        if self._agent_httpd is not None:
            return self
        runner = self._runner
        facade = AgentWorldFacade(runner)
        lock = self._lock
        expected_token_bytes = self._controller_token.encode("utf-8")
        max_body = self._max_body_bytes

        class _BaseJsonHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
                raw = json.dumps(payload, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                raw_len = self.headers.get("Content-Length")
                if raw_len is None or raw_len == "":
                    return {}
                try:
                    length = int(raw_len)
                except ValueError as exc:
                    raise _BadRequestError(
                        f"invalid Content-Length: {raw_len!r}"
                    ) from exc
                if length < 0:
                    raise _BadRequestError("negative Content-Length")
                if length > max_body:
                    raise _PayloadTooLargeError(
                        f"request body exceeds limit ({length} > {max_body} bytes)"
                    )
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                if not raw:
                    return {}
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise _BadRequestError(f"invalid JSON body: {exc}") from exc
                if not isinstance(data, dict):
                    raise _BadRequestError("JSON body must be an object")
                return data

        class _AgentDoorHandler(_BaseJsonHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/mcp":
                    self.send_response(405)
                    self.send_header("Allow", "POST")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parsed.path == "/health":
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "door": "agent",
                            "world_runtime": facade.world_runtime,
                            "domain": facade.domain,
                            "benchmark_id": facade.benchmark_id,
                        },
                    )
                    return
                if parsed.path == "/tools":
                    with lock:
                        tools = facade.list_tools()
                    self._send_json(200, {"tools": tools})
                    return
                self._send_json(404, {"error": f"unknown agent path {parsed.path}"})

            def do_DELETE(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/mcp":
                    self.send_response(405)
                    self.send_header("Allow", "POST")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(404, {"error": f"unknown agent path {parsed.path}"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                try:
                    body = self._read_json()
                except _PayloadTooLargeError as exc:
                    self._send_json(413, {"error": str(exc)})
                    return
                except _BadRequestError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                if parsed.path == "/respond":
                    content = (
                        body.get("content")
                        if "content" in body
                        else body.get("message", body.get("text"))
                    )
                    if not isinstance(content, str):
                        self._send_json(
                            400, {"error": "content (string) is required for /respond"}
                        )
                        return
                    try:
                        with lock:
                            res = facade.step_respond(content)
                        self._send_json(200, res)
                    except BenchError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if parsed.path.startswith("/tools/"):
                    raw_name = urllib.parse.unquote(parsed.path[len("/tools/") :])
                    if raw_name.startswith("user:"):
                        self._send_json(
                            403,
                            {
                                "error": "user tools are not accessible on the agent door"
                            },
                        )
                        return
                    if "requestor" in body:
                        self._send_json(
                            403,
                            {
                                "error": "requestor parameter is forbidden on the agent door"
                            },
                        )
                        return
                    arguments = body.get("arguments")
                    if arguments is None and "arguments" not in body:
                        arguments = dict(body)
                    if arguments is not None and not isinstance(arguments, Mapping):
                        self._send_json(
                            400,
                            {
                                "error": "arguments must be a JSON object",
                            },
                        )
                        return
                    if isinstance(arguments, Mapping) and "requestor" in arguments:
                        self._send_json(
                            403,
                            {
                                "error": "requestor parameter is forbidden on the agent door"
                            },
                        )
                        return
                    try:
                        with lock:
                            res = facade.call_tool(raw_name, arguments or {})
                        self._send_json(200, res)
                    except BenchError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if parsed.path == "/mcp":
                    req_id = body.get("id")
                    method = body.get("method")
                    if "id" not in body or (
                        isinstance(method, str) and method.startswith("notifications/")
                    ):
                        self.send_response(202)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    raw_params = body.get("params")
                    if raw_params is not None and not isinstance(raw_params, Mapping):
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": -32602,
                                    "message": "params must be a JSON object",
                                },
                            },
                        )
                        return
                    params = raw_params or {}
                    if method == "initialize":
                        protocol_version = str(
                            params.get("protocolVersion") or "2024-11-05"
                        )
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "protocolVersion": protocol_version,
                                    "capabilities": {"tools": {}},
                                    "serverInfo": {
                                        "name": f"fi-alk-{facade.world_runtime}",
                                        "version": "1.0.0",
                                    },
                                },
                            },
                        )
                        return
                    if method == "tools/list":
                        with lock:
                            raw_tools = facade.list_tools()
                        mcp_tools = []
                        for t in raw_tools:
                            fn = t.get("function") or {}
                            raw_schema = fn.get("parameters")
                            input_schema = (
                                dict(raw_schema)
                                if isinstance(raw_schema, Mapping) and raw_schema
                                else {"type": "object", "properties": {}}
                            )
                            input_schema.setdefault("type", "object")
                            mcp_tools.append(
                                {
                                    "name": fn.get("name", ""),
                                    "description": fn.get("description", ""),
                                    "inputSchema": input_schema,
                                }
                            )
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"tools": mcp_tools},
                            },
                        )
                        return
                    if method == "tools/call":
                        tool_name = params.get("name")
                        raw_tool_args = params.get("arguments")
                        if raw_tool_args is not None and not isinstance(
                            raw_tool_args, Mapping
                        ):
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32602,
                                        "message": "params.arguments must be a JSON object",
                                    },
                                },
                            )
                            return
                        tool_args = raw_tool_args or {}
                        if not isinstance(tool_name, str) or not tool_name:
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32602,
                                        "message": "params.name is required",
                                    },
                                },
                            )
                            return
                        if (
                            tool_name.startswith("user:")
                            or "requestor" in params
                            or (
                                isinstance(tool_args, Mapping)
                                and "requestor" in tool_args
                            )
                        ):
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32602,
                                        "message": "user tools and requestor parameter are forbidden on the agent door",
                                    },
                                },
                            )
                            return
                        try:
                            with lock:
                                res = facade.call_tool(tool_name, tool_args)
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "result": {
                                        "content": [
                                            {
                                                "type": "text",
                                                "text": str(res.get("result", "")),
                                            }
                                        ],
                                        "isError": bool(res.get("error", False)),
                                    },
                                },
                            )
                        except BenchError as exc:
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {"code": -32000, "message": str(exc)},
                                },
                            )
                        return
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": f"Method not found: {method!r}",
                            },
                        },
                    )
                    return

                self._send_json(404, {"error": f"unknown agent path {parsed.path}"})

        class _ControllerDoorHandler(_BaseJsonHandler):
            def _authorized(self) -> bool:
                header = self.headers.get("Authorization") or ""
                if not header.startswith("Bearer "):
                    return False
                supplied_bytes = header[len("Bearer ") :].encode("utf-8")
                return hmac.compare_digest(supplied_bytes, expected_token_bytes)

            def do_GET(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "door": "controller",
                            "world_runtime": runner.world_runtime,
                            "domain": runner.domain,
                        },
                    )
                    return
                if parsed.path == "/user/tools":
                    with lock:
                        user_tools = (
                            runner.list_user_tools()  # type: ignore[union-attr]
                            if hasattr(runner, "list_user_tools")
                            else []
                        )
                    self._send_json(200, {"tools": user_tools})
                    return
                if parsed.path.startswith("/user/brief/"):
                    if not hasattr(runner, "user_simulator_brief"):
                        self._send_json(
                            400,
                            {
                                "error": "user simulator briefs are not supported on this world runtime"
                            },
                        )
                        return
                    task_id = urllib.parse.unquote(parsed.path[len("/user/brief/") :])
                    try:
                        with lock:
                            brief = runner.user_simulator_brief(task_id)
                        self._send_json(200, brief)
                    except BenchError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(
                    404, {"error": f"unknown controller path {parsed.path}"}
                )

            def do_POST(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                parsed = urllib.parse.urlparse(self.path)
                try:
                    body = self._read_json()
                except _PayloadTooLargeError as exc:
                    self._send_json(413, {"error": str(exc)})
                    return
                except _BadRequestError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                if parsed.path == "/reset":
                    task_id = body.get("task_id")
                    if not isinstance(task_id, str) or not task_id:
                        self._send_json(400, {"error": "task_id is required"})
                        return
                    try:
                        with lock:
                            obs = runner.reset(task_id)
                        self._send_json(200, obs)
                    except BenchError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if parsed.path == "/finalize":
                    agent_messages = body.get("agent_messages")
                    try:
                        with lock:
                            artifacts = runner.finalize(agent_messages=agent_messages)
                        self._send_json(200, artifacts)
                    except BenchError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if parsed.path.startswith("/user/tools/"):
                    if not hasattr(runner, "call_user_tool"):
                        self._send_json(
                            400,
                            {"error": "user tools are only available on tau2 worlds"},
                        )
                        return
                    raw_name = urllib.parse.unquote(parsed.path[len("/user/tools/") :])
                    arguments = body.get("arguments")
                    if arguments is None and "arguments" not in body:
                        arguments = dict(body)
                    if arguments is not None and not isinstance(arguments, Mapping):
                        self._send_json(
                            400,
                            {
                                "error": "arguments must be a JSON object",
                            },
                        )
                        return
                    try:
                        with lock:
                            res = runner.call_user_tool(raw_name, arguments or {})  # type: ignore[union-attr]
                        self._send_json(200, res)
                    except BenchError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                self._send_json(
                    404, {"error": f"unknown controller path {parsed.path}"}
                )

        self._agent_httpd = ThreadingHTTPServer(
            (self._host, self._port), _AgentDoorHandler
        )
        self._controller_httpd = ThreadingHTTPServer(
            (self._host, self._controller_port), _ControllerDoorHandler
        )
        self._agent_thread = threading.Thread(
            target=self._agent_httpd.serve_forever,
            name=f"tau-agent-door-{runner.domain}",
            daemon=True,
        )
        self._controller_thread = threading.Thread(
            target=self._controller_httpd.serve_forever,
            name=f"tau-controller-door-{runner.domain}",
            daemon=True,
        )
        self._agent_thread.start()
        self._controller_thread.start()
        return self

    def stop(self) -> None:
        if self._agent_httpd is not None:
            self._agent_httpd.shutdown()
            self._agent_httpd.server_close()
            self._agent_httpd = None
        if self._controller_httpd is not None:
            self._controller_httpd.shutdown()
            self._controller_httpd.server_close()
            self._controller_httpd = None
        if self._agent_thread is not None:
            self._agent_thread.join(timeout=5.0)
            self._agent_thread = None
        if self._controller_thread is not None:
            self._controller_thread.join(timeout=5.0)
            self._controller_thread = None

    def __enter__(self) -> TauWorldToolServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


__all__ = [
    "MAX_REQUEST_BODY_BYTES",
    "AgentWorldFacade",
    "TauWorldToolServer",
]
