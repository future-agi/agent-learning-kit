"""Provider-webhook tool proxy for Retell / Retell Chat / Vapi on public benchmarks.

Public benchmark trials spin up an ephemeral per-trial ``TauWorldToolServer`` inside
``svc-control`` so each scenario gets a clean isolated world state. Provider-imported
agents (Retell, Retell Chat, Vapi), however, send webhook tool requests through a
per-world public ingress tunnel wired once at world provisioning time.

This proxy sits on the world's ``tools`` HTTP capability port (bound to ``0.0.0.0``),
reuses :func:`fi.alk.harness.release_tool_server.make_handler` for Vapi/Retell webhook
parsing, request-binding enforcement, and 15k response limits, authenticates each request
against ``ALK_BENCHMARK_ACTIVE_CALL_FILE``, and forwards tool calls to the active trial's
loopback ``TauWorldToolServer`` URL recorded in ``ALK_BENCHMARK_PROXY_TARGET_FILE``.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fi.alk.harness import request_binding
from fi.alk.harness.benchmark_mcp_proxy import (
    _DEFAULT_TIMEOUT_SECONDS,
    _load_tool_map,
    _read_target_url,
)
from fi.alk.harness.bindings import BoundResult
from fi.alk.harness.release_tool_server import (
    BindingCheck,
    Refused,
    make_handler,
)


def file_binding(active_call_file: Path) -> BindingCheck:
    """Verify a bound request against the world's harness-owned active-call file."""

    def check(headers: Any, body: Any, requests: list[tuple[str, Any]]) -> None:
        active = request_binding.read_active_call_file(active_call_file)
        reason = request_binding.refusal(active, headers, body)
        if reason is None:
            return
        call_id = request_binding.provider_call_id(body)
        tools = [tool for tool, _ in requests]
        sys.stderr.write(
            f"benchmark_provider_proxy: refused reason={reason} "
            f"provider_call_id={call_id} tools={tools}\n"
        )
        raise Refused(reason)

    return check


class TauDoorWorld:
    """World adapter forwarding provider tool calls to the active ``TauWorldToolServer``."""

    def __init__(
        self,
        target_file: Path,
        tool_map: Mapping[str, str] | None = None,
        *,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._target_file = target_file
        self._tool_map = dict(tool_map or {})
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._last_target_url: str | None = None
        self._remembered: dict[tuple[str, str, str], BoundResult] = {}
        self.handlers: tuple[str, ...] = tuple(sorted(self._tool_map.values()))
        self.binding: Any = None

    def call(
        self,
        name: str,
        arguments: Any,
        *,
        provider_call_id: str | None = None,
        tool_call_id: str | None = None,
        remember: bool = False,
        call_execution_id: str | None = None,
    ) -> BoundResult:
        del call_execution_id
        target_url = _read_target_url(self._target_file)
        if not target_url:
            return BoundResult(
                status="error",
                content="",
                error="benchmark_world_inactive: no active benchmark trial tool server is bound",
            )
        dedup_key = (
            (target_url, provider_call_id, tool_call_id)
            if remember and provider_call_id and tool_call_id
            else None
        )
        with self._lock:
            if target_url != self._last_target_url:
                self._remembered.clear()
                self._last_target_url = target_url
            if dedup_key is not None and dedup_key in self._remembered:
                return self._remembered[dedup_key]

            mapped = self._tool_map.get(name, name)
            args_payload = {} if arguments is None else arguments
            payload = json.dumps({"arguments": args_payload}, default=str).encode(
                "utf-8"
            )
            url = f"{target_url}/tools/{urllib.parse.quote(mapped, safe='')}"
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(
                    req, timeout=self._timeout_seconds
                ) as resp:
                    raw_body = resp.read()
            except urllib.error.HTTPError as exc:
                err_raw = exc.read().decode("utf-8", errors="replace")
                err_msg = err_raw or f"HTTP {exc.code}"
                try:
                    err_parsed = json.loads(err_raw)
                    if isinstance(err_parsed, Mapping) and err_parsed.get("error"):
                        err_msg = str(err_parsed["error"])
                except ValueError:
                    pass
                return BoundResult(status="error", content="", error=err_msg)
            except Exception as exc:  # noqa: BLE001
                return BoundResult(
                    status="error",
                    content="",
                    error=f"benchmark_proxy_forward_failed: {exc}",
                )

            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                content = raw_body.decode("utf-8", errors="replace")
                outcome = BoundResult(status="ok", content=content, result=content)
            else:
                if isinstance(parsed, Mapping) and "result" in parsed:
                    raw_result = parsed["result"]
                    content = (
                        raw_result
                        if isinstance(raw_result, str)
                        else json.dumps(raw_result, default=str)
                    )
                    outcome = BoundResult(
                        status="ok", content=content, result=raw_result
                    )
                else:
                    content = json.dumps(parsed, default=str)
                    outcome = BoundResult(status="ok", content=content, result=parsed)

            if dedup_key is not None:
                self._remembered[dedup_key] = outcome
            return outcome


def main() -> int:
    port = int(os.environ.get("PORT") or "8080")
    tool_path = os.environ.get("TOOL_PATH", "/provider/tools")
    event_path = os.environ.get("EVENT_PATH", "/provider/events")
    target_path_raw = os.environ.get("ALK_BENCHMARK_PROXY_TARGET_FILE", "").strip()
    if not target_path_raw:
        sys.stderr.write(
            "benchmark_provider_proxy: ALK_BENCHMARK_PROXY_TARGET_FILE is required\n"
        )
        return 2
    active_call_raw = os.environ.get("ALK_BENCHMARK_ACTIVE_CALL_FILE", "").strip()
    if not active_call_raw:
        sys.stderr.write(
            "benchmark_provider_proxy: ALK_BENCHMARK_ACTIVE_CALL_FILE is required\n"
        )
        return 2
    binding_raw = os.environ.get("ALK_BENCHMARK_PROXY_BINDING_FILE", "").strip()
    tool_map = _load_tool_map(Path(binding_raw)) if binding_raw else {}

    world = TauDoorWorld(Path(target_path_raw), tool_map)
    handler = make_handler(
        world,
        tool_path,
        event_path,
        binding=file_binding(Path(active_call_raw)),
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
