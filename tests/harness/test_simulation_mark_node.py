"""The Node mark hook in a real Node process: its own suite, and the option the sandbox sets."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from fi.alk.harness import process_runtime as pr

_NODE = shutil.which("node")
_SUITE = (
    Path(__file__).parent
    / "fixtures"
    / "node_simulation_mark"
    / "simulation_mark_node.test.cjs"
)
_HOOK = Path(pr.__file__).with_name("simulation_mark_node.cjs")

pytestmark = pytest.mark.skipif(_NODE is None, reason="needs node")


def test_node_suite_passes() -> None:
    result = subprocess.run(
        [_NODE, "--test", str(_SUITE)], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_node_loads_the_hook_from_the_option_the_sandbox_sets(tmp_path: Path) -> None:
    world = tmp_path / 'w0 "agent"'
    world.mkdir()
    hook = world / _HOOK.name
    shutil.copyfile(_HOOK, hook)
    for program in (["-e", "0"], ["--input-type=module", "-e", "await 0"]):
        result = subprocess.run(
            [_NODE, *program],
            env={
                "NODE_OPTIONS": pr._node_require_option(hook),
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:9/v1/traces",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == "simulation mark hook: applied\n"


def test_node_reads_only_first_line_of_two_line_call_file(tmp_path: Path) -> None:
    import http.server
    import json
    import os
    import threading

    received: list[dict] = []

    class Collector(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            received.append(json.loads(body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        call_file = tmp_path / "simulation_call_execution_id"
        call_file.write_text("ep-2line\n2\n", encoding="utf-8")
        start_ns = call_file.stat().st_mtime_ns + 1_000
        port = server.server_address[1]
        script = f"""
const http = require("node:http");
const body = JSON.stringify({{
  resourceSpans: [{{
    resource: {{ attributes: [{{ key: "service.name", value: {{ stringValue: "agent" }} }}] }},
    scopeSpans: [{{
      scope: {{ name: "agent" }},
      spans: [{{
        traceId: "0af7651916cd43dd8448eb211c80319c",
        spanId: "b7ad6b7169203331",
        name: "llm",
        startTimeUnixNano: "{start_ns}",
        endTimeUnixNano: "{start_ns + 1000}",
        attributes: [{{ key: "fi.span.kind", value: {{ stringValue: "LLM" }} }}]
      }}]
    }}]
  }}]
}});
const req = http.request("http://127.0.0.1:{port}/v1/traces", {{
  method: "POST",
  headers: {{ "content-type": "application/json", "content-length": Buffer.byteLength(body) }}
}}, (res) => {{ res.resume(); res.on("end", () => process.exit(0)); }});
req.end(body);
"""
        result = subprocess.run(
            [_NODE, "-e", script],
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
                "OTEL_RESOURCE_ATTRIBUTES": "service.name=customer,fi.simulation.origin=simulation",
                "FI_SIMULATION_EXPORT": "our_keys",
                "FI_SIMULATION_CALL_FILE": str(call_file),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert len(received) == 1
        span_attrs = {
            a["key"]: a["value"]["stringValue"]
            for a in received[0]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
        }
        assert span_attrs["fi.simulator.call_execution_id"] == "ep-2line"
    finally:
        server.shutdown()
        server.server_close()
