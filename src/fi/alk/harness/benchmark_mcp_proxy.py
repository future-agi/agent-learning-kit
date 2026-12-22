"""Loopback MCP/tool forwarder for user code agents running on public benchmark worlds.

Public benchmark trials spin up an ephemeral per-trial ``TauWorldToolServer`` inside
``svc-control`` so each scenario gets a clean isolated world state. A user's code agent
process, however, starts once per world with a fixed ``ALK_WORLD_DOOR_URL``.

This tiny stdlib-only proxy sits on the fixed ``world_mcp`` port allocated for the world,
exposes ``GET /healthz`` for readiness probing, and forwards ``POST /mcp``, ``GET /tools``,
and ``POST /tools/<name>`` to the active trial's loopback Agent Door URL recorded by
``svc-control`` in ``ALK_BENCHMARK_PROXY_TARGET_FILE``.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_DEFAULT_TIMEOUT_SECONDS = 60.0
_MAX_BODY_BYTES = 10 * 1024 * 1024


def _read_target_url(target_file: Path) -> str | None:
    try:
        raw = target_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    # Defense-in-depth: only ever forward to local loopback Agent Door URLs.
    if not (
        raw.startswith("http://127.0.0.1:") or raw.startswith("http://localhost:")
    ):
        return None
    return raw.rstrip("/")


def _load_tool_map(binding_file: Path | None) -> dict[str, str]:
    """Optional agent_tool -> world_tool rename map from binding.json (tool_routed mode)."""
    if binding_file is None or not binding_file.is_file():
        return {}
    try:
        raw = json.loads(binding_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    mapping: dict[str, str] = {}
    for entry in raw.get("tools") or ():
        if not isinstance(entry, dict):
            continue
        agent_tool = str(entry.get("agent_tool") or "").strip()
        steps = entry.get("steps") or ()
        if (
            agent_tool
            and isinstance(steps, list)
            and len(steps) == 1
            and isinstance(steps[0], dict)
        ):
            world_tool = str(steps[0].get("world_tool") or "").strip()
            if world_tool and world_tool != agent_tool:
                mapping[agent_tool] = world_tool
    return mapping


def _rewrite_mcp_body(body: bytes, tool_map: dict[str, str]) -> bytes:
    if not tool_map or not body:
        return body
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body
    if not isinstance(parsed, dict) or parsed.get("method") != "tools/call":
        return body
    params = parsed.get("params")
    if isinstance(params, dict):
        name = params.get("name")
        if isinstance(name, str) and name in tool_map:
            params["name"] = tool_map[name]
            return json.dumps(parsed).encode("utf-8")
    return body


def _allowed_forward_path(
    method: str, raw_path: str, tool_map: dict[str, str]
) -> str | None:
    """Allow only declared MCP and single-segment tool routes to be forwarded."""
    if not raw_path or "#" in raw_path or "\\" in raw_path or "\x00" in raw_path:
        return None
    path, sep, _query = raw_path.partition("?")
    if sep:
        return None
    decoded = urllib.parse.unquote(path)
    if ".." in decoded or "\\" in decoded or "\x00" in decoded:
        return None
    if path == "/mcp" and method in ("GET", "POST", "DELETE"):
        return "/mcp"
    if path == "/tools" and method == "GET":
        return "/tools"
    if method == "POST" and path.startswith("/tools/"):
        raw_tool = path[len("/tools/") :]
        decoded_tool = urllib.parse.unquote(raw_tool)
        if (
            not raw_tool
            or "/" in raw_tool
            or "/" in decoded_tool
            or decoded_tool in (".", "..")
        ):
            return None
        if raw_tool in tool_map:
            return f"/tools/{tool_map[raw_tool]}"
        return f"/tools/{raw_tool}"
    return None


def make_handler(
    target_file: Path,
    tool_map: dict[str, str],
) -> type[BaseHTTPRequestHandler]:
    class _BenchmarkProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _forward(self, method: str) -> None:
            if self.path == "/healthz" or self.path == "/health":
                self._send_json(200, {"status": "ok", "proxy": "benchmark_mcp_proxy"})
                return

            target_base = _read_target_url(target_file)
            if not target_base:
                self._send_json(
                    503,
                    {
                        "error": "benchmark_world_inactive",
                        "message": "No active benchmark trial tool server is currently bound.",
                    },
                )
                return

            length = int(self.headers.get("Content-Length") or "0")
            if length > _MAX_BODY_BYTES:
                self._send_json(413, {"error": "request body too large"})
                return
            body = self.rfile.read(length) if length > 0 else b""

            forward_path = _allowed_forward_path(method, self.path, tool_map)
            if forward_path is None:
                self._send_json(403, {"error": "path_not_allowed"})
                return
            if method == "POST" and forward_path == "/mcp":
                body = _rewrite_mcp_body(body, tool_map)

            headers = {"Accept": self.headers.get("Accept") or "application/json"}
            if self.headers.get("Content-Type"):
                headers["Content-Type"] = self.headers["Content-Type"]

            req = urllib.request.Request(
                f"{target_base}{forward_path}",
                data=body if method in ("POST", "PUT", "PATCH") else None,
                method=method,
                headers=headers,
            )
            try:
                with urllib.request.urlopen(
                    req, timeout=_DEFAULT_TIMEOUT_SECONDS
                ) as resp:
                    resp_body = resp.read()
                    content_type = resp.headers.get("Content-Type") or "application/json"
                    self.send_response(resp.status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    self.wfile.write(resp_body)
            except urllib.error.HTTPError as exc:
                err_body = exc.read()
                self.send_response(exc.code)
                self.send_header(
                    "Content-Type",
                    exc.headers.get("Content-Type") or "application/json",
                )
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
            except Exception as exc:  # noqa: BLE001
                self._send_json(
                    502,
                    {
                        "error": "benchmark_proxy_forward_failed",
                        "message": str(exc),
                    },
                )

        def do_GET(self) -> None:  # noqa: N802
            self._forward("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._forward("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._forward("DELETE")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    return _BenchmarkProxyHandler


def main() -> int:
    port = int(os.environ.get("PORT") or "8090")
    target_path_raw = os.environ.get("ALK_BENCHMARK_PROXY_TARGET_FILE", "").strip()
    if not target_path_raw:
        sys.stderr.write(
            "benchmark_mcp_proxy: ALK_BENCHMARK_PROXY_TARGET_FILE is required\n"
        )
        return 2
    target_file = Path(target_path_raw)
    binding_raw = os.environ.get("ALK_BENCHMARK_PROXY_BINDING_FILE", "").strip()
    tool_map = _load_tool_map(Path(binding_raw)) if binding_raw else {}

    server = ThreadingHTTPServer(
        ("127.0.0.1", port), make_handler(target_file, tool_map)
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
