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


def _start_json_collector():
    import http.server
    import json
    import threading

    received: list[tuple[dict[str, str], dict]] = []

    class Collector(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            headers = {k.lower(): v for k, v in self.headers.items()}
            received.append((headers, json.loads(body)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, received


def _attr_map(attributes: list[dict]) -> dict[str, object]:
    out: dict[str, object] = {}
    for entry in attributes:
        val = entry.get("value") or {}
        if "stringValue" in val:
            out[entry["key"]] = val["stringValue"]
        elif "intValue" in val:
            out[entry["key"]] = int(val["intValue"])
        elif "doubleValue" in val:
            out[entry["key"]] = float(val["doubleValue"])
        elif "boolValue" in val:
            out[entry["key"]] = bool(val["boolValue"])
    return out


def _write_fake_openai_and_traceai(node_modules: Path) -> None:
    openai_dir = node_modules / "openai"
    (openai_dir / "shims").mkdir(parents=True)
    (openai_dir / "package.json").write_text('{"name":"openai","main":"index.js"}')
    (openai_dir / "shims" / "node.js").write_text(
        "module.exports = { runtime: 'node' };\n", encoding="utf-8"
    )
    (openai_dir / "index.js").write_text(
        "class OpenAI {\n"
        "  constructor(opts) { this.baseURL = opts && opts.baseURL; }\n"
        "  async complete() {\n"
        "    if (this.baseURL) {\n"
        "      await fetch(this.baseURL + '/v1/chat/completions', {\n"
        "        method: 'POST', body: '{}'\n"
        "      });\n"
        "    }\n"
        "    return { model: 'gpt-4o-mini', usage: { in: 12, out: 8 } };\n"
        "  }\n"
        "}\n"
        "module.exports = { OpenAI };\n",
        encoding="utf-8",
    )
    inst_dir = node_modules / "@traceai" / "openai"
    inst_dir.mkdir(parents=True)
    (inst_dir / "package.json").write_text(
        '{"name":"@traceai/openai","main":"index.js"}'
    )
    (inst_dir / "index.js").write_text(
        "class OpenAIInstrumentation {\n"
        "  constructor(opts) { this.opts = opts; this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() {\n"
        "    this.enabled = false;\n"
        "    if (this._orig) this._cls.prototype.complete = this._orig;\n"
        "  }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    this._cls = mod.OpenAI;\n"
        "    this._orig = mod.OpenAI.prototype.complete;\n"
        "    const self = this;\n"
        "    mod.OpenAI.prototype.complete = async function (...args) {\n"
        "      const tracer = self.provider.getTracer('@traceai/fi-instrumentation-openai');\n"
        "      const span = tracer.startSpan('openai.chat', { kind: 2 });\n"
        "      span.setAttributes({\n"
        "        'llm.model_name': 'gpt-4o-mini',\n"
        "        'gen_ai.usage.input_tokens': 12,\n"
        "        'gen_ai.usage.output_tokens': 8,\n"
        "        'fi.span.kind': 'LLM',\n"
        "        'input.value': 'secret prompt',\n"
        "        'output.value': 'secret reply',\n"
        "        'llm.tools': '[{\"name\":\"secret_tool\"}]',\n"
        "      });\n"
        "      span.addEvent('exception', { 'exception.message': 'secret error' });\n"
        "      span.setStatus({ code: 2, message: 'secret failure text' });\n"
        "      try {\n"
        "        return await self._orig.apply(this, args);\n"
        "      } finally {\n"
        "        span.end();\n"
        "      }\n"
        "    };\n"
        "  }\n"
        "}\n"
        "module.exports = { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )


def test_node_measure_untraced_agent_exports_only_model_tokens_timing_and_call_id(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    _write_fake_openai_and_traceai(node_modules)
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-untraced-1\n1\n", encoding="utf-8")
    server, received = _start_json_collector()
    model_server, _model_received = _start_json_collector()
    try:
        port = server.server_address[1]
        model_port = model_server.server_address[1]
        # Require a subpath first to verify instrumentation waits for main 'openai' entry.
        script = (
            "require('openai/shims/node');\n"
            "const { OpenAI } = require('openai');\n"
            "(async () => {\n"
            f"  await new OpenAI({{ baseURL: 'http://127.0.0.1:{model_port}' }}).complete();\n"
            "  process.exit(0);\n"
            "})();\n"
        )
        result = subprocess.run(
            [_NODE, "-e", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_PATH": str(node_modules),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "FI_SIMULATION_MODEL_HOSTS": "127.0.0.1",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "service.name=customer-secret-svc,"
                    "project_name=fi-sim-hidden,"
                    "fi.simulation.origin=simulation,"
                    "fi.simulation.job_id=job-99"
                ),
                "FI_SIMULATION_CALL_FILE": str(call_file),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert len(received) == 1
        headers, payload = received[0]
        assert headers["x-api-key"] == "ingest-key"
        assert headers["x-secret-key"] == "ingest-secret"
        res_attrs = _attr_map(payload["resourceSpans"][0]["resource"]["attributes"])
        assert res_attrs["project_name"] == "fi-sim-hidden"
        assert res_attrs["fi.simulation.origin"] == "simulation"
        assert "service.name" not in res_attrs
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(spans) == 1
        span = spans[0]
        assert span["kind"] == 3
        attrs = _attr_map(span["attributes"])
        assert attrs["llm.model_name"] == "gpt-4o-mini"
        assert attrs["gen_ai.usage.input_tokens"] == 12
        assert attrs["gen_ai.usage.output_tokens"] == 8
        assert attrs["fi.simulator.call_execution_id"] == "call-untraced-1"
        assert "fi.simulation.instrumentation" not in attrs
        assert "input.value" not in attrs
        assert "output.value" not in attrs
        assert "llm.tools" not in attrs
        assert span["events"] == []
        assert span["status"] == {"code": 2}
        assert int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"])
    finally:
        server.shutdown()
        server.server_close()
        model_server.shutdown()
        model_server.server_close()


def test_node_measure_self_traced_agent_keeps_own_tracing_and_yields(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    _write_fake_openai_and_traceai(node_modules)
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-self-traced-1\n", encoding="utf-8")
    measure_server, measure_received = _start_json_collector()
    customer_server, customer_received = _start_json_collector()
    try:
        m_port = measure_server.server_address[1]
        c_port = customer_server.server_address[1]
        script = (
            "const { OpenAI } = require('openai');\n"
            "const { OpenAIInstrumentation } = require('@traceai/openai');\n"
            "(async () => {\n"
            "  const own = new OpenAIInstrumentation();\n"
            "  own.enable();\n"
            "  await new OpenAI().complete();\n"
            f"  await fetch('http://127.0.0.1:{c_port}/v1/traces', {{\n"
            "    method: 'POST',\n"
            "    headers: { 'content-type': 'application/json', 'x-api-key': 'customer-key' },\n"
            "    body: JSON.stringify({ own: true }),\n"
            "  });\n"
            "})();\n"
        )
        result = subprocess.run(
            [_NODE, "-e", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_PATH": str(node_modules),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{m_port}/v1/traces",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://127.0.0.1:{c_port}/v1/traces",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                ),
                "FI_SIMULATION_CALL_FILE": str(call_file),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert len(customer_received) == 1
        c_headers, c_payload = customer_received[0]
        assert c_headers["x-api-key"] == "customer-key"
        assert c_payload == {"own": True}
        assert len(measure_received) == 1
        m_spans = measure_received[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        m_attrs = _attr_map(m_spans[0]["attributes"])
        assert m_attrs["fi.simulation.instrumentation"] == "partial"
        assert m_attrs["fi.simulator.call_execution_id"] == "call-self-traced-1"
    finally:
        measure_server.shutdown()
        measure_server.server_close()
        customer_server.shutdown()
        customer_server.server_close()


def test_node_measure_uncovered_sdk_and_raw_model_host_mark_call_partial(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    genai_dir = node_modules / "@google" / "genai"
    genai_dir.mkdir(parents=True)
    (genai_dir / "package.json").write_text('{"name":"@google/genai","main":"index.js"}')
    (genai_dir / "index.js").write_text("module.exports = { GoogleGenAI: class {} };\n")
    undici_dir = node_modules / "undici"
    undici_dir.mkdir(parents=True)
    (undici_dir / "package.json").write_text('{"name":"undici","main":"index.js"}')
    (undici_dir / "index.js").write_text(
        "module.exports = { request: async () => ({ statusCode: 200 }) };\n"
    )

    for label, call_id, script, extra_env in [
        (
            "uncovered_sdk",
            "call-genai-1",
            "require('@google/genai');\n",
            {},
        ),
        (
            "raw_fetch",
            "call-raw-fetch-1",
            "",
            {"FI_SIMULATION_MODEL_HOSTS": "127.0.0.1"},
        ),
        (
            "undici_request",
            "call-undici-1",
            "const u = require('undici');\n"
            "u.request('http://127.0.0.1:9999/v1/chat/completions');\n",
            {"FI_SIMULATION_MODEL_HOSTS": "127.0.0.1"},
        ),
    ]:
        call_file = tmp_path / f"call_{label}"
        call_file.write_text(f"{call_id}\n", encoding="utf-8")
        measure_server, measure_received = _start_json_collector()
        model_server, _model_received = _start_json_collector()
        try:
            m_port = measure_server.server_address[1]
            model_port = model_server.server_address[1]
            run_script = script or (
                f"fetch('http://127.0.0.1:{model_port}/v1/chat/completions', "
                "{ method: 'POST', body: '{}' });\n"
            )
            result = subprocess.run(
                [_NODE, "-e", run_script],
                cwd=tmp_path,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "NODE_PATH": str(node_modules),
                    "NODE_OPTIONS": pr._node_require_option(_HOOK),
                    "FI_SIMULATION_INSTRUMENT": "traceai",
                    "FI_SIMULATION_TRACES_ENDPOINT": (
                        f"http://127.0.0.1:{m_port}/v1/traces"
                    ),
                    "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                    "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                    "OTEL_RESOURCE_ATTRIBUTES": (
                        "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                    ),
                    "FI_SIMULATION_CALL_FILE": str(call_file),
                    **extra_env,
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            assert len(measure_received) == 1
            spans = measure_received[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
            attrs = _attr_map(spans[0]["attributes"])
            assert attrs["fi.simulation.instrumentation"] == "partial"
            assert attrs["fi.simulator.call_execution_id"] == call_id
        finally:
            measure_server.shutdown()
            measure_server.server_close()
            model_server.shutdown()
            model_server.server_close()
