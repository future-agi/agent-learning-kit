"""Serve source-declared MCP Toolbox SQL tools against an isolated world database."""

from __future__ import annotations

import contextvars
import json
import keyword
import logging
import os
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_CALL_EXECUTION_HEADER_BYTES = b"x-alk-call-execution-id"
_CALL_EXECUTION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_toolbox_call_execution_id", default=None
)


def _sign_hook_record(record: dict[str, Any]) -> dict[str, Any]:
    hook = sys.modules.get("simulation_mark_bootstrap")
    signer = getattr(hook, "sign_hook_record", None) if hook is not None else None
    if signer is None:
        return record
    try:
        normalized = json.loads(json.dumps(record, default=str, sort_keys=True))
        return signer(normalized)
    except Exception:  # noqa: BLE001 - signing failure must not break tool execution
        return record


def _read_call_file(trace_path: Path | None = None) -> str | None:
    candidates = [
        os.environ.get("FI_SIMULATION_CALL_FILE", "").strip(),
        os.environ.get("ALK_CALL_EXECUTION_FILE", "").strip(),
    ]
    if trace_path is not None:
        candidates.append(str(trace_path.parent.parent / "simulation_call_execution_id"))
    for candidate in candidates:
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


def _header_call_execution_id(scope: dict[str, Any]) -> str | None:
    for raw_name, raw_value in scope.get("headers") or ():
        if raw_name.lower() == _CALL_EXECUTION_HEADER_BYTES:
            decoded = raw_value.decode("latin-1").strip()
            if decoded:
                return decoded
    return None


def _signature(parameters: list[dict[str, Any]]) -> str:
    names: list[str] = []
    reserved = {"_execute", "_spec", "_name", "_database_url", "_records_url", "_trace_path", "locals"}
    python_types = {
        "string": "str",
        "integer": "int",
        "number": "float",
        "boolean": "bool",
    }
    for parameter in parameters:
        name = str(parameter.get("name") or "")
        if (
            not name.isidentifier()
            or keyword.iskeyword(name)
            or name in reserved
            or unicodedata.normalize("NFKC", name) != name
        ):
            raise RuntimeError(f"unsupported Toolbox parameter name: {name!r}")
        reserved.add(name)
        names.append(f"{name}: {python_types.get(str(parameter.get('type')), 'str')}")
    return ", ".join(names)


# A bundle sealed before the world's role ran the tools runs them as the door, with `public` on its path: a function or
# operator of the world's named like a system one could then run with the door's rights. Checked once per database.
_SHADOWS = (
    "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%' "
    "AND EXISTS (SELECT 1 FROM pg_proc s WHERE s.pronamespace = 11::oid AND s.proname = p.proname) "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 1255::oid AND d.objid = p.oid "
    "AND d.deptype = 'e'::\"char\")"
)
_SHADOW_FREE: dict[str, bool] = {}


def _door_path_is_shadow_free(database_url: str) -> bool:
    import psycopg

    if database_url not in _SHADOW_FREE:
        with psycopg.connect(database_url, autocommit=True, options="-c search_path=pg_catalog,pg_temp") as check:
            _SHADOW_FREE[database_url] = check.execute(_SHADOWS).fetchone()[0] == 0
    return _SHADOW_FREE[database_url]


def _execute(
    tool_name: str,
    spec: dict[str, Any],
    arguments: dict[str, Any],
    *,
    database_url: str,
    trace_path: Path,
    records_url: str = "",
    call_execution_id: str | None = None,
) -> str:
    """Run a tool's statement with the world's own role (`records_url`; a bundle sealed before it has only the door's)
    and log it with the door's: a trigger or a statement of the customer's never runs with the door's rights."""
    import psycopg

    ordered = [
        arguments[str(parameter["name"])] for parameter in spec.get("parameters") or []
    ]
    started = time.time()
    result: Any = None
    error: str | None = None
    try:
        if not records_url and not _door_path_is_shadow_free(database_url):
            raise RuntimeError(
                "door_path_refused: this environment was sealed before its tools ran with the world's own role, and "
                "the world defines a function named like a system one; rebuild the environment"
            )
        # A bundle sealed before the world's role was given here runs the statement as the door: the system's own
        # functions come first, and the statement still finds the world's tables.
        with psycopg.connect(
            records_url or database_url,
            autocommit=True,
            cursor_factory=psycopg.RawCursor,
            **({} if records_url else {"options": "-c search_path=pg_catalog,public,pg_temp"}),
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(str(spec["statement"]), ordered)
                if cursor.description:
                    columns = [item.name for item in cursor.description]
                    result = [
                        dict(zip(columns, row, strict=True))
                        for row in cursor.fetchall()
                    ]
                else:
                    result = {"rows_affected": cursor.rowcount}
        return json.dumps(result, default=str, separators=(",", ":"))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        active_call_id = (
            (call_execution_id.strip() if isinstance(call_execution_id, str) else "")
            or _CALL_EXECUTION_ID.get()
            or _read_call_file(trace_path)
        ) or None
        try:
            # The world's own call log, as the tool proxy keeps it: what reached the world.
            # The door's role, on the system's own search path (`world_door.PINNED_SEARCH_PATH`; this file ships alone).
            # Whose call it was and what came of it are written, never left to a column's default: a failed call
            # is faulted. A log made before those columns were kept takes the basic row.
            basic = (
                tool_name,
                json.dumps(arguments, default=str),
                json.dumps(result, default=str),
                error is None,
                error or "",
                started,
            )
            outcome_label = "committed" if error is None else "faulted"
            with psycopg.connect(database_url, autocommit=True, options="-c search_path=pg_catalog,pg_temp") as log:
                try:
                    if active_call_id:
                        log.execute(
                            "INSERT INTO public._alk_tool_trace(name, arguments, result, ok, error, at, outcome, actor_id, call_execution_id) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                            (*basic, outcome_label, "agent", active_call_id),
                        )
                    else:
                        log.execute(
                            "INSERT INTO public._alk_tool_trace(name, arguments, result, ok, error, at, outcome, actor_id) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                            (*basic, outcome_label, "agent"),
                        )
                except psycopg.errors.UndefinedColumn:
                    if active_call_id:
                        try:
                            log.execute(
                                "INSERT INTO public._alk_tool_trace(name, arguments, result, ok, error, at, outcome, actor_id) "
                                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                                (*basic, outcome_label, "agent"),
                            )
                        except psycopg.errors.UndefinedColumn:
                            log.execute(
                                "INSERT INTO public._alk_tool_trace(name, arguments, result, ok, error, at) "
                                "VALUES (%s, %s, %s, %s, %s, %s)",
                                basic,
                            )
                    else:
                        log.execute(
                            "INSERT INTO public._alk_tool_trace(name, arguments, result, ok, error, at) "
                            "VALUES (%s, %s, %s, %s, %s, %s)",
                            basic,
                        )
        except Exception as unlogged:  # noqa: BLE001 - the log must never change the tool's response
            logger.warning("call log not written: %s", type(unlogged).__name__)
            logger.debug("the failure in full", exc_info=True)
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "name": tool_name,
            "arguments": arguments,
            "output": result,
            "is_error": error is not None,
            "error": error,
            "at": started,
        }
        if active_call_id:
            record["call_execution_id"] = active_call_id
        signed = _sign_hook_record(record)
        with trace_path.open("a", encoding="utf-8") as trace:
            trace.write(
                json.dumps(
                    signed,
                    default=str,
                    sort_keys=True,
                )
                + "\n"
            )


def _json_accepted(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """Request headers that ask for JSON by name when the client takes any type.

    The server only answers in JSON, and the MCP SDK sends JSON only to a request that names it;
    a Toolbox client accepts anything (``*/*``) and would be refused with 406.
    """
    accept = b",".join(value for name, value in headers if name.lower() == b"accept")
    types = {part.split(b";")[0].strip().lower() for part in accept.split(b",") if part.strip()}
    if types and not types & {b"*/*", b"application/*"}:
        return headers
    kept = [(name, value) for name, value in headers if name.lower() != b"accept"]
    return [*kept, (b"accept", b"application/json")]


def _application(
    definitions: dict[str, Any], database_url: str, trace_path: Path, *, records_url: str = ""
):
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP(
            "source-mcp-toolbox",
            streamable_http_path="/mcp/",
            json_response=True,
            stateless_http=True,
            host="127.0.0.1",
        )
        application_factory = server.streamable_http_app
    else:
        server = MCPServer("source-mcp-toolbox")

        def application_factory():
            return server.streamable_http_app(
                streamable_http_path="/mcp/",
                json_response=True,
                stateless_http=True,
                host="127.0.0.1",
            )
    for position, (tool_name, spec) in enumerate(definitions["tools"].items()):
        namespace: dict[str, Any] = {
            "_execute": _execute,
            "_spec": spec,
            "_name": tool_name,
            "_database_url": database_url,
            "_records_url": records_url,
            "_trace_path": trace_path,
        }
        exec(  # noqa: S102 - compiled only from validated declarative parameter names
            f"def generated_{position}({_signature(spec.get('parameters') or [])}):\n"
            "    return _execute(_name, _spec, locals(), "
            "database_url=_database_url, trace_path=_trace_path, records_url=_records_url)\n",
            namespace,
        )
        server.tool(name=tool_name, description=str(spec.get("description") or ""))(
            namespace[f"generated_{position}"]
        )

    application = application_factory()

    async def toolset_compatible(
        scope: dict[str, Any], receive: Any, send: Any
    ) -> None:
        """Toolbox clients append a toolset name to ``/mcp/`` and accept any type; MCP itself does not."""

        if scope.get("type") == "http" and scope.get("path") == "/health":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"status":"ok"}'})
            return
        if scope.get("type") == "http" and str(scope.get("path") or "").startswith(
            "/mcp/"
        ):
            scope = {
                **scope,
                "path": "/mcp/",
                "raw_path": b"/mcp/",
                "headers": _json_accepted(list(scope.get("headers") or [])),
            }
        token = _CALL_EXECUTION_ID.set(_header_call_execution_id(scope))
        try:
            await application(scope, receive, send)
        finally:
            _CALL_EXECUTION_ID.reset(token)

    return toolset_compatible


if __name__ == "__main__":
    import uvicorn

    definitions = json.loads(Path("toolbox.json").read_text(encoding="utf-8"))
    uvicorn.run(
        _application(
            definitions,
            os.environ["DATABASE_URL"],
            Path(os.environ["HARNESS_TOOL_TRACE"]),
            records_url=os.environ.get("WORLD_RECORDS_DATABASE_URL", ""),
        ),
        host="0.0.0.0",
        port=int(os.environ["PORT"]),
    )
