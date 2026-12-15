"""The tool server a composed release bundle runs once per world (`environment-releases.md` §6.1).

It executes the environment release's own handlers against the world's PostgreSQL database,
through the run's agent binding (`binding.json` beside it; absent means canonical), and answers
the provider shapes that reach it:

- Vapi: ``POST <TOOL_PATH>/...`` with ``{"message": {"type": "tool-calls", "toolCallList": ...}}``,
  always answered 200 ``{"results": [...]}``; any other Vapi message is acknowledged with ``{}``.
- Retell custom functions: ``POST <TOOL_PATH>/...`` with ``{name, call|chat, args}``, answered 200
  with the rendered content or ``{"error": reason}``.
- Args only (``POST <TOOL_PATH>/<tool>``) and canonical calls (``POST /tools/<name>`` with
  ``{id, arguments}``): only while ``REQUEST_BINDING`` is off.
- Provider events: ``POST <EVENT_PATH>/...``, acknowledged.

With ``REQUEST_BINDING=1`` a tool request runs only when it carries the world's clone secret and
the active call's token (§6.2); anything else is recorded in ``_alk_stray_calls`` and never runs.

A bound request is run once per provider operation: its effect, its trace and the outcome it was
answered with commit together, and a repeat delivery is answered from that stored outcome. Vapi
names the operation (``toolCallList[].id``). Retell sends no id beside ``{name, call, args}``; the
one it has is the ``tool_call_id`` of the invocation in the call's (or chat's) transcript, which
counts only when that invocation is the transcript's last, names this tool with these arguments,
and has no result yet (`retell_operation_id`). A Retell request without one runs unremembered: a
retry of it would run twice, so the routed tools ALK installs set ``max_retry: 0`` and Retell
never retries them (`provider_import`). Name, arguments and order are never used as the key: an
agent that books the same slot twice made two calls, and folding them into one would hide it.

Every call runs through ``world_tools.WorldTools``, the one execution path the release proofs
(suite sealing, binding proofs) use too, so a proof exercises exactly what a run executes. The
module is copied into the bundle and run as a script on the ALK interpreter, hence absolute
imports.
"""

from __future__ import annotations

import inspect
import json
import os
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fi.alk.harness import request_binding
from fi.alk.harness.world_door import read_call_execution_id_file

RESULT_LIMIT = 15_000
BINDING_FILE = "binding.json"
_TOO_LONG = "the result exceeded the 15,000 character limit"


def _parsed(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _one_line(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return " ".join(text.splitlines())


def retell_operation_id(body: Any, name: str, arguments: Any) -> str | None:
    """The ``tool_call_id`` Retell gave this invocation, read from the transcript it sends
    (``call.transcript_with_tool_calls``, or a chat's ``chat.message_with_tool_calls``), or None.

    Retell documents no per-request id; its example request carries the invocation being answered
    as the transcript's last ``tool_call_invocation``, and a retry repeats the request. Anything
    else (another tool or other arguments last, a result already given, no transcript) is not
    taken for this invocation: a wrong id would answer a new call with an old call's outcome."""
    if not isinstance(body, dict):
        return None
    entries = None
    for holder, key in (
        ("call", "transcript_with_tool_calls"),
        ("chat", "message_with_tool_calls"),
    ):
        found = body.get(holder)
        if isinstance(found, dict) and isinstance(found.get(key), list):
            entries = found[key]
            break
    if not entries:
        return None
    entries = [entry for entry in entries if isinstance(entry, dict)]
    invocations = [
        entry for entry in entries if entry.get("role") == "tool_call_invocation"
    ]
    if not invocations:
        return None
    last = invocations[-1]
    tool_id = str(last.get("tool_call_id") or "")
    answered = any(
        entry.get("role") == "tool_call_result"
        and str(entry.get("tool_call_id") or "") == tool_id
        for entry in entries
    )
    if (
        not tool_id
        or answered
        or str(last.get("name") or "") != name
        or _parsed(last.get("arguments") or {}) != arguments
    ):
        return None
    return tool_id


class Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


BindingCheck = Callable[[Any, Any, list[tuple[str, Any]]], None]


def postgres_binding(database_url: str) -> BindingCheck:
    """Verify a request against ``_alk_active_call`` in PostgreSQL, recording strays."""
    import psycopg

    def check(headers: Any, body: Any, requests: list[tuple[str, Any]]) -> None:
        token = request_binding.token_from_request(headers, body)
        with psycopg.connect(database_url, autocommit=True) as connection:
            active = connection.execute(
                "SELECT token, secret_sha256 FROM _alk_active_call WHERE slot = 1"
            ).fetchone()
            reason = request_binding.refusal(active, headers, body)
            if reason is None:
                return
            for tool, arguments in requests:
                connection.execute(
                    "INSERT INTO _alk_stray_calls "
                    "(provider_call_id, token, tool, arguments, reason, at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (
                        request_binding.provider_call_id(body),
                        token,
                        tool,
                        request_binding.stray_arguments(arguments),
                        reason,
                        time.time(),
                    ),
                )
        raise Refused(reason)

    return check


def make_handler(
    world: Any,
    tool_path: str,
    event_path: str,
    *,
    binding: BindingCheck | None = None,
) -> type[BaseHTTPRequestHandler]:
    tool_path = "/" + tool_path.strip("/")
    event_path = "/" + event_path.strip("/")
    request_binding_on = binding is not None
    handlers = sorted(getattr(world, "handlers", ()) or ())
    world_binding = getattr(world, "binding", None)
    agent_tools = (
        sorted(tool.name for tool in getattr(world_binding, "agent_tools", None) or [])
        or handlers
    )

    try:
        call_params = inspect.signature(world.call).parameters
        has_var_keyword = any(
            param.kind is inspect.Parameter.VAR_KEYWORD
            for param in call_params.values()
        )
        pass_call_execution_id = (
            "call_execution_id" in call_params or has_var_keyword
        )
        pass_result_limit = "result_limit" in call_params or has_var_keyword
    except (TypeError, ValueError):
        pass_call_execution_id = False
        pass_result_limit = False

    def call(
        name: str,
        arguments: Any,
        call_id: str | None = None,
        tool_id: str | None = None,
        call_execution_id: str | None = None,
        *,
        result_limit: int | None = None,
    ) -> Any:
        # Only a bound request is remembered: its tables exist and its ids are the provider's.
        extra: dict[str, Any] = (
            {"call_execution_id": call_execution_id}
            if pass_call_execution_id
            else {}
        )
        if result_limit is not None and pass_result_limit:
            extra["result_limit"] = result_limit
        return world.call(
            name,
            arguments,
            provider_call_id=call_id,
            tool_call_id=tool_id,
            remember=request_binding_on,
            **extra,
        )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _send(self, status: int, content: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _reply(self, status: int, body: Any) -> None:
            self._send(
                status,
                json.dumps(body, default=str).encode("utf-8"),
                "application/json",
            )

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path.split("?", 1)[0] == "/health":
                self._reply(
                    200,
                    {
                        "ok": True,
                        "tools": handlers,
                        "agent_tools": agent_tools,
                    },
                )
                return
            self._reply(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            path = self.path.split("?", 1)[0].rstrip("/")
            size = int(self.headers.get("content-length") or 0)
            try:
                body = json.loads(self.rfile.read(size) or b"{}")
            except ValueError:
                self._reply(400, {"error": "body must be JSON"})
                return
            is_tool_path = path == tool_path or path.startswith(tool_path + "/")
            message = body.get("message") if isinstance(body, dict) else None
            if path == event_path or path.startswith(event_path + "/"):
                self._reply(200, {})
            elif is_tool_path and isinstance(message, dict):
                if message.get("type") == "tool-calls":
                    self._vapi(body, message)
                else:
                    self._reply(200, {})
            elif (
                is_tool_path
                and isinstance(body, dict)
                and {"name", "args"} <= set(body)
            ):
                self._retell(body)
            elif request_binding_on:
                self._reply(404, {"error": "not found"})
            elif path.startswith("/tools/"):
                self._canonical(path.removeprefix("/tools/"), body)
            elif is_tool_path:
                execution_id = (
                    request_binding.call_execution_id_from_request(self.headers, body)
                    or read_call_execution_id_file()
                )
                self._answer_retell(
                    call(
                        path.rsplit("/", 1)[-1],
                        body,
                        call_execution_id=execution_id,
                        result_limit=RESULT_LIMIT,
                    )
                )
            else:
                self._reply(404, {"error": "not found"})

        def _vapi(self, body: dict[str, Any], message: dict[str, Any]) -> None:
            entries = [
                entry if isinstance(entry, dict) else {}
                for entry in message.get("toolCallList") or []
            ]
            requests = [
                (
                    str((entry.get("function") or {}).get("name") or ""),
                    _parsed((entry.get("function") or {}).get("arguments", {})),
                )
                for entry in entries
            ]
            if binding is not None:
                try:
                    binding(self.headers, body, requests)
                except Refused as refused:
                    if refused.reason == "bad_secret":
                        self._reply(401, {"error": "bad_secret"})
                        return
                    self._reply(
                        200,
                        {
                            "results": [
                                {
                                    "toolCallId": entry.get("id"),
                                    "error": f"request refused: {refused.reason}",
                                }
                                for entry in entries
                            ]
                        },
                    )
                    return
            call_id = request_binding.provider_call_id(body)
            execution_id = (
                request_binding.call_execution_id_from_request(self.headers, body)
                or read_call_execution_id_file()
            )
            results = []
            for entry, (name, arguments) in zip(entries, requests, strict=True):
                tool_id = str(entry.get("id") or "") or None
                outcome = call(name, arguments, call_id, tool_id, execution_id)
                results.append(
                    {"toolCallId": entry.get("id")}
                    | (
                        {"result": _one_line(outcome.content)}
                        if outcome.status == "ok"
                        else {"error": _one_line(outcome.error or outcome.status)}
                    )
                )
            self._reply(200, {"results": results})

        def _retell(self, body: dict[str, Any]) -> None:
            name, arguments = str(body["name"]), _parsed(body["args"])
            if binding is not None:
                try:
                    binding(self.headers, body, [(name, arguments)])
                except Refused as refused:
                    if refused.reason == "bad_secret":
                        self._reply(401, {"error": "bad_secret"})
                    else:
                        self._reply(
                            200, {"error": f"request refused: {refused.reason}"}
                        )
                    return
            execution_id = (
                request_binding.call_execution_id_from_request(self.headers, body)
                or read_call_execution_id_file()
            )
            self._answer_retell(
                call(
                    name,
                    arguments,
                    request_binding.provider_call_id(body),
                    retell_operation_id(body, name, arguments),
                    execution_id,
                    result_limit=RESULT_LIMIT,
                )
            )

        def _answer_retell(self, outcome: Any) -> None:
            if outcome.status != "ok":
                self._reply(200, {"error": outcome.error or outcome.status})
            else:
                is_json = True
                try:
                    json.loads(outcome.content)
                except ValueError:
                    is_json = False
                self._send(
                    200,
                    outcome.content.encode("utf-8"),
                    "application/json" if is_json else "text/plain; charset=utf-8",
                )

        def _canonical(self, name: str, body: Any) -> None:
            body = body if isinstance(body, dict) else {}
            execution_id = (
                request_binding.call_execution_id_from_request(self.headers, body)
                or read_call_execution_id_file()
            )
            outcome = call(
                name, _parsed(body.get("arguments", {})), call_execution_id=execution_id
            )
            self._reply(
                500 if outcome.status == "fault" else 200,
                {
                    "id": body.get("id"),
                    "status": outcome.status,
                    "content": outcome.content
                    if outcome.status == "ok"
                    else outcome.error,
                    "result": outcome.result,
                },
            )

    return Handler


def main() -> None:
    from fi.alk.harness.releases import load_agent_binding, load_servers, load_tools
    from fi.alk.harness.world_tools import WorldTools, attach_servers, load_handlers

    here = Path(__file__).resolve().parent
    binding_file = here / BINDING_FILE
    database_url = os.environ["DATABASE_URL"]
    world = WorldTools(
        load_handlers(here / "tools.json", here / "handlers"),
        load_tools(here),
        database_url,
        binding=load_agent_binding(binding_file) if binding_file.is_file() else None,
        attached=attach_servers(
            load_servers(here), os.environ.get("WORLD_READER_DATABASE_URL"), cwd=here
        ),
    )
    handler = make_handler(
        world,
        os.environ.get("TOOL_PATH", "/provider/tools"),
        os.environ.get("EVENT_PATH", "/provider/events"),
        binding=postgres_binding(database_url)
        if os.environ.get("REQUEST_BINDING") == "1"
        else None,
    )
    ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), handler).serve_forever()


if __name__ == "__main__":
    main()
