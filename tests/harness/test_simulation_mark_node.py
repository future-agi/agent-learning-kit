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
    for name in pr._NODE_MARK_FILES:
        shutil.copyfile(_HOOK.with_name(name), world / name)
    hook = world / _HOOK.name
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


def test_a_node_child_of_a_hooked_python_process_exports_with_our_key(
    tmp_path: Path,
) -> None:
    import json
    import os
    import sys

    world = tmp_path / "world"
    world.mkdir()
    for name in dict.fromkeys(
        ("simulation_mark_bootstrap.py", *pr._NODE_MARK_FILES, *pr._NODE_TOOL_TRACE_FILES)
    ):
        shutil.copyfile(_HOOK.with_name(name), world / name)
    (world / "sitecustomize.py").write_text(
        pr._SIMULATION_MARK_SITECUSTOMIZE, encoding="utf-8"
    )
    mark = pr._node_require_option(world / _HOOK.name)
    tool = pr._node_require_option(world / "tool_trace_node.cjs")
    server, received = _start_json_collector()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/traces"
        agent = f"""
if (JSON.stringify(process.env).includes("ingest-")) process.exit(9);
await fetch({url!r}, {{ method: "POST", body: "{{}}",
  headers: {{ "content-type": "application/json", "x-api-key": "customer-key" }} }});
"""
        node = [_NODE, "--input-type=module", "-e", agent]
        spawn = (
            "import json, os, subprocess, sys\n"
            "assert 'FI_SIMULATION_INGEST_API_KEY' not in os.environ\n"
            "subprocess.run(json.loads(sys.argv[1]), check=True)\n"
        )
        project = tmp_path / "project"
        project.mkdir()
        bun = tmp_path / "bin" / "bun"
        bun.parent.mkdir()
        bun.write_text('#!/bin/sh\ntest -z "$FI_SIMULATION_INGEST_API_KEY"\n')
        bun.chmod(0o755)
        (project / "agent.mjs").write_text(agent)
        tools = project / "node_modules" / ".bin"
        tools.mkdir(parents=True)
        for name, text in {
            "npm-tool": f'#!/usr/bin/env node\nimport("{project}/agent.mjs");\n',
            "pnpm-tool": f'#!/bin/sh\n  exec node  "{project}/agent.mjs" "$@"\n',
            "shell-tool": f'#!/bin/sh\nnode "{project}/agent.mjs"\n',
        }.items():
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        for command, options in (
            (node, mark),
            (node, f"{mark} {tool}"),
            (node, tool),
            ([str(bun)], mark),
            (["npm-tool"], mark),
            (["node_modules/.bin/npm-tool"], mark),
            (["pnpm-tool"], mark),
            (["shell-tool"], mark),
        ):
            result = subprocess.run(
                [sys.executable, "-c", spawn, json.dumps(command)],
                env={
                    "PATH": os.pathsep.join(
                        [
                            str(tools),
                            str(Path(_NODE).parent),
                            os.environ.get("PATH", ""),
                        ]
                    ),
                    "PYTHONPATH": str(world),
                    "NODE_OPTIONS": options,
                    "ALK_HOOK_AUTH_TOKEN": "token",
                    "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                    "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": url,
                },
                cwd=project,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
        assert [headers["x-api-key"] for headers, _ in received] == [
            "ingest-key",
            "ingest-key",
            "customer-key",
            "ingest-key",
            "ingest-key",
            "ingest-key",
            "",
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_python_hook_captures_project_root_at_start_and_checks_child_cwd(
    tmp_path: Path,
) -> None:
    import json
    import os
    import sys

    world = tmp_path / "world"
    world.mkdir()
    for name in dict.fromkeys(
        ("simulation_mark_bootstrap.py", *pr._NODE_MARK_FILES, *pr._NODE_TOOL_TRACE_FILES)
    ):
        shutil.copyfile(_HOOK.with_name(name), world / name)
    (world / "sitecustomize.py").write_text(
        pr._SIMULATION_MARK_SITECUSTOMIZE, encoding="utf-8"
    )
    hooks = " ".join(
        pr._node_require_option(world / name)
        for name in (_HOOK.name, "tool_trace_node.cjs")
    )
    project = tmp_path / "project"
    other = tmp_path / "other"
    for folder in (project, other):
        folder.mkdir()
        fake = folder / "node"
        fake.write_text(
            '#!/bin/sh\nprintf "%s|%s" "$FI_SIMULATION_INGEST_API_KEY" "$ALK_HOOK_AUTH_TOKEN"\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
    own_dir = project / "own"
    own_dir.mkdir()
    own_node = own_dir / "node"
    own_node.write_text(
        '#!/bin/sh\nprintf "%s|%s" "$FI_SIMULATION_INGEST_API_KEY" "$ALK_HOOK_AUTH_TOKEN"\n',
        encoding="utf-8",
    )
    own_node.chmod(0o755)
    tool = project / "tool"
    tool.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    tool.chmod(0o755)

    server, received = _start_json_collector()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/traces"
        export_js = (
            f'await fetch({url!r}, {{ method: "POST", body: "{{}}", '
            'headers: { "content-type": "application/json", "x-api-key": "customer-key" } });'
        )
        parent_code = (
            "import json, os, subprocess, sys\n"
            f"project_node = {str(project / 'node')!r}\n"
            f"other_dir = {str(other)!r}\n"
            f"other_node = {str(other / 'node')!r}\n"
            f"project_dir = {str(project)!r}\n"
            f"tool = {str(tool)!r}\n"
            f"real_node = {_NODE!r}\n"
            f"export_js = {export_js!r}\n"
            "same_dir = subprocess.run([project_node], capture_output=True, text=True, check=True).stdout\n"
            "child_cwd = subprocess.run([other_node], cwd=other_dir, capture_output=True, text=True, check=True).stdout\n"
            "os.chdir(other_dir)\n"
            "after_chdir = subprocess.run([project_node], capture_output=True, text=True, check=True).stdout\n"
            "rel_path_env = {**os.environ, 'PATH': 'own' + os.pathsep + os.environ['PATH']}\n"
            "rel_path_tool = subprocess.run([tool], cwd=project_dir, env=rel_path_env, capture_output=True, text=True, check=True).stdout\n"
            "subprocess.run([real_node, '--input-type=module', '-e', export_js], check=True)\n"
            "print(json.dumps({'same_dir': same_dir, 'child_cwd': child_cwd, 'after_chdir': after_chdir, 'rel_path_tool': rel_path_tool}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", parent_code],
            env={
                "PATH": os.pathsep.join(
                    [str(Path(_NODE).parent), os.environ.get("PATH", "")]
                ),
                "PYTHONPATH": str(world),
                "NODE_OPTIONS": hooks,
                "ALK_HOOK_AUTH_TOKEN": "token",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": url,
            },
            cwd=project,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {
            "same_dir": "|",
            "child_cwd": "|",
            "after_chdir": "|",
            "rel_path_tool": "|",
        }
        assert [headers["x-api-key"] for headers, _ in received] == ["ingest-key"]
    finally:
        server.shutdown()
        server.server_close()


def test_a_projects_own_node_tool_gets_the_ingest_key_and_never_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import simulation_mark_bootstrap as bootstrap

    monkeypatch.setattr(bootstrap, "_HOOK_AUTH_TOKEN", "token")
    monkeypatch.setattr(bootstrap, "_CACHED_INGEST", ("ingest-key", "ingest-secret"))
    monkeypatch.chdir(tmp_path)
    tool = tmp_path / "tool"
    tool.write_text("#!/usr/bin/env node\n")
    hooks = " ".join(
        pr._node_require_option(_HOOK.with_name(name))
        for name in (_HOOK.name, "tool_trace_node.cjs")
    )
    search_path = str(Path(_NODE).parent)

    given = dict(bootstrap._node_child_pairs([str(tool)], hooks, search_path))
    assert set(given) == {
        "FI_SIMULATION_INGEST_API_KEY",
        "FI_SIMULATION_INGEST_SECRET_KEY",
    }
    assert "ALK_HOOK_AUTH_TOKEN" in dict(
        bootstrap._node_child_pairs([_NODE], hooks, search_path)
    )


def test_the_script_rules_of_both_mark_hooks_match() -> None:
    import json

    from fi.alk.harness import simulation_mark_bootstrap as bootstrap

    shared = _HOOK.with_name(pr._NODE_HOOK_PROGRAMS)
    result = subprocess.run(
        [
            _NODE,
            "-e",
            (
                "const p = require(process.argv[1]);\n"
                "const g = p.listProgramGroups();\n"
                "console.log(JSON.stringify({\n"
                "  frozen: Object.isFrozen(p),\n"
                "  setsExported: Object.values(p).some((v) => v instanceof Set),\n"
                "  shells: [...g.systemShells],\n"
                "  start: p.SCRIPT_START_BYTES,\n"
                "  toolchain: [...g.toolchainNames],\n"
                "}));\n"
            ),
            str(shared),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    loaded = json.loads(result.stdout)
    assert loaded["frozen"] is True
    assert loaded["setsExported"] is False
    assert set(loaded["shells"]) == bootstrap._SYSTEM_SHELLS
    assert int(loaded["start"]) == bootstrap._SCRIPT_START_BYTES
    assert set(loaded["toolchain"]) == bootstrap._HOOKED_NODE_LAUNCHERS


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
            for a in received[0]["resourceSpans"][0]["scopeSpans"][0]["spans"][0][
                "attributes"
            ]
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


def _write_fake_anthropic_and_traceai(
    node_modules: Path, *, scope_name: str = "@traceai/instrumentation-anthropic"
) -> None:
    anth_dir = node_modules / "@anthropic-ai" / "sdk"
    anth_dir.mkdir(parents=True, exist_ok=True)
    (anth_dir / "package.json").write_text(
        '{"name":"@anthropic-ai/sdk","main":"index.js"}'
    )
    (anth_dir / "index.js").write_text(
        "class Anthropic {\n"
        "  constructor(opts) { this.baseURL = opts && opts.baseURL; }\n"
        "  async complete() {\n"
        "    if (this.baseURL) {\n"
        "      await fetch(this.baseURL + '/v1/messages', {\n"
        "        method: 'POST', body: '{}'\n"
        "      });\n"
        "    }\n"
        "    return { model: 'claude-3-5-sonnet', usage: { in: 15, out: 9 } };\n"
        "  }\n"
        "}\n"
        "module.exports = { Anthropic };\n",
        encoding="utf-8",
    )
    inst_dir = node_modules / "@traceai" / "anthropic"
    inst_dir.mkdir(parents=True, exist_ok=True)
    (inst_dir / "package.json").write_text(
        '{"name":"@traceai/anthropic","main":"index.js"}'
    )
    (inst_dir / "index.js").write_text(
        "class AnthropicInstrumentation {\n"
        "  constructor(opts) { this.opts = opts; this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() {\n"
        "    this.enabled = false;\n"
        "    if (this._orig) this._cls.prototype.complete = this._orig;\n"
        "  }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    this._cls = mod.Anthropic;\n"
        "    this._orig = mod.Anthropic.prototype.complete;\n"
        "    const self = this;\n"
        "    mod.Anthropic.prototype.complete = async function (...args) {\n"
        f"      const tracer = self.provider.getTracer({scope_name!r});\n"
        "      const span = tracer.startSpan('anthropic.messages', { kind: 2 });\n"
        "      span.setAttributes({\n"
        "        'llm.model_name': 'claude-3-5-sonnet',\n"
        "        'gen_ai.usage.input_tokens': 15,\n"
        "        'gen_ai.usage.output_tokens': 9,\n"
        "        'fi.span.kind': 'LLM',\n"
        "        'input.value': 'secret anthropic prompt',\n"
        "      });\n"
        "      try {\n"
        "        return await self._orig.apply(this, args);\n"
        "      } finally {\n"
        "        span.end();\n"
        "      }\n"
        "    };\n"
        "  }\n"
        "}\n"
        "module.exports = { AnthropicInstrumentation };\n",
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
    (genai_dir / "package.json").write_text(
        '{"name":"@google/genai","main":"index.js"}'
    )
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


def test_node_measure_anthropic_real_scope_and_arbitrary_sdk_scope_not_marked_partial(
    tmp_path: Path,
) -> None:
    import os

    for label, scope_name in [
        ("real_anthropic", "@traceai/instrumentation-anthropic"),
        ("arbitrary_sdk_scope", "@traceai/custom-unlisted-scope"),
    ]:
        case_dir = tmp_path / label
        node_modules = case_dir / "node_modules"
        _write_fake_openai_and_traceai(node_modules)
        _write_fake_anthropic_and_traceai(node_modules, scope_name=scope_name)
        call_file = case_dir / "simulation_call_execution_id"
        call_file.write_text(f"call-{label}\n", encoding="utf-8")
        server, received = _start_json_collector()
        model_server, _model_received = _start_json_collector()
        try:
            port = server.server_address[1]
            model_port = model_server.server_address[1]
            script = (
                "const { Anthropic } = require('@anthropic-ai/sdk');\n"
                "const { OpenAI } = require('openai');\n"
                "(async () => {\n"
                f"  await new Anthropic({{ baseURL: 'http://127.0.0.1:{model_port}' }}).complete();\n"
                f"  await new OpenAI({{ baseURL: 'http://127.0.0.1:{model_port}' }}).complete();\n"
                "  process.exit(0);\n"
                "})();\n"
            )
            result = subprocess.run(
                [_NODE, "-e", script],
                cwd=case_dir,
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
                        "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                    ),
                    "FI_SIMULATION_CALL_FILE": str(call_file),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            all_spans = [
                span
                for _hdrs, payload in received
                for rs in payload["resourceSpans"]
                for ss in rs["scopeSpans"]
                for span in ss["spans"]
            ]
            assert len(all_spans) == 2
            models = set()
            for span in all_spans:
                attrs = _attr_map(span["attributes"])
                models.add(attrs["llm.model_name"])
                assert attrs["fi.simulator.call_execution_id"] == f"call-{label}"
                assert "fi.simulation.instrumentation" not in attrs
                assert "input.value" not in attrs
            assert models == {"claude-3-5-sonnet", "gpt-4o-mini"}
        finally:
            server.shutdown()
            server.server_close()
            model_server.shutdown()
            model_server.server_close()


def test_node_measure_concurrent_raw_fetch_and_unended_stream_still_mark_partial(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    _write_fake_openai_and_traceai(node_modules)
    # Add slow complete + abandoned stream helper onto fake openai & instrumentor.
    (node_modules / "openai" / "index.js").write_text(
        "class OpenAI {\n"
        "  constructor(opts) { this.baseURL = opts && opts.baseURL; }\n"
        "  async complete() {\n"
        "    await new Promise((r) => setTimeout(r, 80));\n"
        "    if (this.baseURL) {\n"
        "      await fetch(this.baseURL + '/v1/chat/completions', {\n"
        "        method: 'POST', body: '{}'\n"
        "      });\n"
        "    }\n"
        "    return { model: 'gpt-4o-mini' };\n"
        "  }\n"
        "  async openAbandonedStream() {\n"
        "    if (this.baseURL) {\n"
        "      await fetch(this.baseURL + '/v1/chat/completions', {\n"
        "        method: 'POST', body: '{}'\n"
        "      });\n"
        "    }\n"
        "    return { stream: true };\n"
        "  }\n"
        "}\n"
        "module.exports = { OpenAI };\n",
        encoding="utf-8",
    )
    (node_modules / "@traceai" / "openai" / "index.js").write_text(
        "class OpenAIInstrumentation {\n"
        "  constructor() { this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    const origComplete = mod.OpenAI.prototype.complete;\n"
        "    const origStream = mod.OpenAI.prototype.openAbandonedStream;\n"
        "    const self = this;\n"
        "    mod.OpenAI.prototype.complete = async function (...args) {\n"
        "      const span = self.provider.getTracer('@traceai/fi-instrumentation-openai')\n"
        "        .startSpan('openai.chat', { kind: 2 });\n"
        "      span.setAttribute('llm.model_name', 'gpt-4o-mini');\n"
        "      try { return await origComplete.apply(this, args); } finally { span.end(); }\n"
        "    };\n"
        "    mod.OpenAI.prototype.openAbandonedStream = async function (...args) {\n"
        "      // Intentionally never ends span (simulates uniterated stream).\n"
        "      self.provider.getTracer('@traceai/fi-instrumentation-openai')\n"
        "        .startSpan('openai.stream', { kind: 2 });\n"
        "      return await origStream.apply(this, args);\n"
        "    };\n"
        "  }\n"
        "}\n"
        "module.exports = { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )

    for label, call_id, body_js in [
        (
            "concurrent_raw_fetch",
            "call-concurrent-1",
            "  const client = new OpenAI({ baseURL: MODEL_URL });\n"
            "  await Promise.all([\n"
            "    client.complete(),\n"
            "    (async () => {\n"
            "      await new Promise((r) => setTimeout(r, 20));\n"
            "      await fetch(MODEL_URL + '/v1/raw', { method: 'POST', body: '{}' });\n"
            "    })(),\n"
            "  ]);\n",
        ),
        (
            "abandoned_stream",
            "call-abandoned-1",
            "  const client = new OpenAI({ baseURL: MODEL_URL });\n"
            "  await client.openAbandonedStream();\n"
            "  await fetch(MODEL_URL + '/v1/raw-after-stream', { method: 'POST', body: '{}' });\n",
        ),
    ]:
        call_file = tmp_path / f"call_{label}"
        call_file.write_text(f"{call_id}\n", encoding="utf-8")
        server, received = _start_json_collector()
        model_server, _model_received = _start_json_collector()
        try:
            port = server.server_address[1]
            model_port = model_server.server_address[1]
            script = (
                "const { OpenAI } = require('openai');\n"
                f"const MODEL_URL = 'http://127.0.0.1:{model_port}';\n"
                "(async () => {\n"
                f"{body_js}"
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
                        "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                    ),
                    "FI_SIMULATION_CALL_FILE": str(call_file),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            all_spans = [
                span
                for _hdrs, payload in received
                for rs in payload["resourceSpans"]
                for ss in rs["scopeSpans"]
                for span in ss["spans"]
            ]
            assert any(
                _attr_map(s["attributes"]).get("fi.simulation.instrumentation")
                == "partial"
                and _attr_map(s["attributes"]).get("fi.simulator.call_execution_id")
                == call_id
                for s in all_spans
            ), f"{label} expected partial marker, got {all_spans}"
        finally:
            server.shutdown()
            server.server_close()
            model_server.shutdown()
            model_server.server_close()


def test_node_measure_undici_client_pool_agent_stream_pipeline_mark_partial(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    undici_dir = node_modules / "undici"
    undici_dir.mkdir(parents=True)
    (undici_dir / "package.json").write_text('{"name":"undici","main":"index.js"}')
    # Mirrors undici v6: private Symbol('url') on Client/Pool with NO .origin getter.
    (undici_dir / "index.js").write_text(
        "const kUrl = Symbol('url');\n"
        "class Dispatcher {\n"
        "  async request(_opts) { return { statusCode: 200 }; }\n"
        "  async stream(_opts, _factory) { return { opaque: null }; }\n"
        "  pipeline(_opts, _handler) { return {}; }\n"
        "}\n"
        "class Client extends Dispatcher {\n"
        "  constructor(origin) { super(); this[kUrl] = new URL(origin); }\n"
        "}\n"
        "class Pool extends Dispatcher {\n"
        "  constructor(origin) { super(); this[kUrl] = new URL(origin); }\n"
        "}\n"
        "class Agent extends Dispatcher {}\n"
        "module.exports = {\n"
        "  Dispatcher, Client, Pool, Agent,\n"
        "  request: async () => ({ statusCode: 200 }),\n"
        "  stream: async () => ({}),\n"
        "  pipeline: () => ({}),\n"
        "};\n",
        encoding="utf-8",
    )

    cases = [
        (
            "client_request",
            "const { Client } = require('undici');\n"
            "new Client('http://127.0.0.1:9999').request({ path: '/v1/chat/completions', method: 'POST' });\n",
        ),
        (
            "pool_stream",
            "const { Pool } = require('undici');\n"
            "new Pool('http://127.0.0.1:9999').stream({ path: '/v1/messages', method: 'POST' }, () => {});\n",
        ),
        (
            "agent_request",
            "const { Agent } = require('undici');\n"
            "new Agent().request({ origin: 'http://127.0.0.1:9999', path: '/v1/chat/completions' });\n",
        ),
        (
            "top_pipeline",
            "const { pipeline } = require('undici');\n"
            "pipeline('http://127.0.0.1:9999/v1/chat/completions', { method: 'POST' }, () => {});\n",
        ),
    ]
    for label, script in cases:
        call_file = tmp_path / f"call_undici_{label}"
        call_file.write_text(f"call-{label}\n", encoding="utf-8")
        server, received = _start_json_collector()
        try:
            port = server.server_address[1]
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
                        "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                    ),
                    "FI_SIMULATION_CALL_FILE": str(call_file),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            assert len(received) == 1, f"{label} received {received}"
            spans = received[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
            attrs = _attr_map(spans[0]["attributes"])
            assert attrs["fi.simulation.instrumentation"] == "partial"
            assert attrs["fi.simulator.call_execution_id"] == f"call-{label}"
        finally:
            server.shutdown()
            server.server_close()


def test_node_measure_esm_agent_instruments_esm_sdk_and_flags_esm_unseen_sdk(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    # Pure ESM openai package + CJS @traceai/openai instrumentor.
    openai_dir = node_modules / "openai"
    openai_dir.mkdir(parents=True)
    (openai_dir / "package.json").write_text(
        '{"name":"openai","type":"module","main":"index.mjs"}'
    )
    (openai_dir / "index.mjs").write_text(
        "export class OpenAI {\n"
        "  constructor(opts) { this.baseURL = opts && opts.baseURL; }\n"
        "  async complete() {\n"
        "    if (this.baseURL) {\n"
        "      await fetch(this.baseURL + '/v1/chat/completions', {\n"
        "        method: 'POST', body: '{}'\n"
        "      });\n"
        "    }\n"
        "    return { model: 'gpt-4o-mini' };\n"
        "  }\n"
        "}\n"
        "export default OpenAI;\n",
        encoding="utf-8",
    )
    inst_dir = node_modules / "@traceai" / "openai"
    inst_dir.mkdir(parents=True)
    (inst_dir / "package.json").write_text(
        '{"name":"@traceai/openai","main":"index.js"}'
    )
    (inst_dir / "index.js").write_text(
        "class OpenAIInstrumentation {\n"
        "  constructor() { this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    const cls = mod.OpenAI || mod.default;\n"
        "    const orig = cls.prototype.complete;\n"
        "    const self = this;\n"
        "    cls.prototype.complete = async function (...args) {\n"
        "      const span = self.provider.getTracer('@traceai/fi-instrumentation-openai')\n"
        "        .startSpan('openai.chat', { kind: 2 });\n"
        "      span.setAttributes({ 'llm.model_name': 'gpt-4o-mini', 'gen_ai.usage.input_tokens': 7 });\n"
        "      try { return await orig.apply(this, args); } finally { span.end(); }\n"
        "    };\n"
        "  }\n"
        "}\n"
        "module.exports = { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )
    genai_dir = node_modules / "@google" / "genai"
    genai_dir.mkdir(parents=True)
    (genai_dir / "package.json").write_text(
        '{"name":"@google/genai","type":"module","main":"index.mjs"}'
    )
    (genai_dir / "index.mjs").write_text(
        "export class GoogleGenAI {}\n", encoding="utf-8"
    )

    # 1. ESM OpenAI agent -> measured cleanly without partial.
    call_ok = tmp_path / "call_esm_ok"
    call_ok.write_text("call-esm-openai-1\n", encoding="utf-8")
    server, received = _start_json_collector()
    model_server, _ = _start_json_collector()
    try:
        port = server.server_address[1]
        model_port = model_server.server_address[1]
        agent_mjs = tmp_path / "agent.mjs"
        agent_mjs.write_text(
            "import OpenAI from 'openai';\n"
            f"await new OpenAI({{ baseURL: 'http://127.0.0.1:{model_port}' }}).complete();\n"
            "process.exit(0);\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [_NODE, str(agent_mjs)],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "FI_SIMULATION_MODEL_HOSTS": "127.0.0.1",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                ),
                "FI_SIMULATION_CALL_FILE": str(call_ok),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert len(received) == 1
        spans = received[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(spans) == 1
        attrs = _attr_map(spans[0]["attributes"])
        assert attrs["llm.model_name"] == "gpt-4o-mini"
        assert attrs["gen_ai.usage.input_tokens"] == 7
        assert attrs["fi.simulator.call_execution_id"] == "call-esm-openai-1"
        assert "fi.simulation.instrumentation" not in attrs
    finally:
        server.shutdown()
        server.server_close()
        model_server.shutdown()
        model_server.server_close()

    # 2. ESM unseen SDK -> marks partial.
    call_unseen = tmp_path / "call_esm_unseen"
    call_unseen.write_text("call-esm-genai-1\n", encoding="utf-8")
    server2, received2 = _start_json_collector()
    try:
        port2 = server2.server_address[1]
        unseen_mjs = tmp_path / "unseen.mjs"
        unseen_mjs.write_text(
            "import { GoogleGenAI } from '@google/genai';\n"
            "void GoogleGenAI;\n"
            "process.exit(0);\n",
            encoding="utf-8",
        )
        result2 = subprocess.run(
            [_NODE, str(unseen_mjs)],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port2}/v1/traces",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                ),
                "FI_SIMULATION_CALL_FILE": str(call_unseen),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result2.returncode == 0, result2.stderr
        assert len(received2) == 1
        spans2 = received2[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        attrs2 = _attr_map(spans2[0]["attributes"])
        assert attrs2["fi.simulation.instrumentation"] == "partial"
        assert attrs2["fi.simulator.call_execution_id"] == "call-esm-genai-1"
    finally:
        server2.shutdown()
        server2.server_close()


def test_node_measure_exit_resends_unacknowledged_inflight_flush(
    tmp_path: Path,
) -> None:
    import http.server
    import json
    import os
    import threading
    import time

    acked_payloads: list[dict] = []
    req_count = {"n": 0}
    first_seen = threading.Event()

    class SlowFirstCollector(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length)
            req_count["n"] += 1
            if req_count["n"] == 1:
                # Hold the first async flush open without acknowledging so process.exit() interrupts it.
                first_seen.set()
                time.sleep(1.2)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass
                return
            acked_payloads.append(json.loads(raw))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowFirstCollector)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        call_file = tmp_path / "call_inflight"
        call_file.write_text("call-inflight-1\n", encoding="utf-8")
        script = (
            "fetch('http://127.0.0.1:9/v1/chat/completions').catch(() => {});\n"
            "// Wait past BATCH_DELAY_MS (200ms) so async flush is in-flight when exit runs.\n"
            "setTimeout(() => process.exit(0), 500);\n"
        )
        result = subprocess.run(
            [_NODE, "-e", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "FI_SIMULATION_MODEL_HOSTS": "127.0.0.1",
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
        assert first_seen.is_set()
        assert len(acked_payloads) >= 1
        spans = acked_payloads[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        attrs = _attr_map(spans[0]["attributes"])
        assert attrs["fi.simulation.instrumentation"] == "partial"
        assert attrs["fi.simulator.call_execution_id"] == "call-inflight-1"
    finally:
        server.shutdown()
        server.server_close()


def test_node_measure_preserves_api_promise_and_wraps_getter_reexports(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"

    # OpenAI >= 5 CJS shape: callable root wrapper with getter re-exports (`OpenAI`, `default`),
    # nested `Chat.Completions.prototype.create` returning a Promise subclass (`FakeAPIPromise`)
    # with `.withResponse()`, `.asResponse()`, and `._thenUnwrap()`, plus `.parse()`.
    openai_dir = node_modules / "openai"
    openai_dir.mkdir(parents=True)
    (openai_dir / "package.json").write_text('{"name":"openai","main":"index.js"}')
    (openai_dir / "index.js").write_text(
        "class FakeAPIPromise extends Promise {\n"
        "  static get [Symbol.species]() {\n"
        "    return Promise;\n"
        "  }\n"
        "  withResponse() {\n"
        "    return this.then((data) => ({ data, response: { status: 200 } }));\n"
        "  }\n"
        "  asResponse() {\n"
        "    return this.then(() => ({ status: 200 }));\n"
        "  }\n"
        "  _thenUnwrap(transform) {\n"
        "    return new FakeAPIPromise((resolve, reject) => {\n"
        "      this.then((data) => resolve(transform(data)), reject);\n"
        "    });\n"
        "  }\n"
        "}\n"
        "class Completions {\n"
        "  constructor(client) { this._client = client; }\n"
        "  create(body) {\n"
        "    const baseURL = this._client && this._client.baseURL;\n"
        "    return new FakeAPIPromise((resolve, reject) => {\n"
        "      Promise.resolve()\n"
        "        .then(() =>\n"
        "          baseURL\n"
        "            ? fetch(baseURL + '/v1/chat/completions', {\n"
        "                method: 'POST', body: JSON.stringify(body || {}),\n"
        "              })\n"
        "            : null,\n"
        "        )\n"
        "        .then(\n"
        "          () => resolve({ model: 'gpt-4o-mini', usage: { in: 11, out: 5 } }),\n"
        "          reject,\n"
        "        );\n"
        "    });\n"
        "  }\n"
        "  parse(body) {\n"
        "    return this.create(body)._thenUnwrap((d) => ({ parsed: true, model: d.model }));\n"
        "  }\n"
        "}\n"
        "class Chat {\n"
        "  constructor(client) { this.completions = new Completions(client); }\n"
        "}\n"
        "Chat.Completions = Completions;\n"
        "class OpenAI {\n"
        "  constructor(opts) {\n"
        "    this.baseURL = opts && opts.baseURL;\n"
        "    this.chat = new Chat(this);\n"
        "  }\n"
        "}\n"
        "OpenAI.Chat = Chat;\n"
        "function OpenAICallable(...args) { return new OpenAI(...args); }\n"
        "Object.defineProperty(OpenAICallable, 'OpenAI', {\n"
        "  enumerable: true, get() { return OpenAI; },\n"
        "});\n"
        "Object.defineProperty(OpenAICallable, 'default', {\n"
        "  enumerable: true, get() { return OpenAI; },\n"
        "});\n"
        "module.exports = OpenAICallable;\n",
        encoding="utf-8",
    )
    inst_openai_dir = node_modules / "@traceai" / "openai"
    inst_openai_dir.mkdir(parents=True)
    (inst_openai_dir / "package.json").write_text(
        '{"name":"@traceai/openai","main":"index.js"}'
    )
    (inst_openai_dir / "index.js").write_text(
        "class OpenAIInstrumentation {\n"
        "  constructor() { this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() { this.enabled = false; }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    const proto = mod.OpenAI.Chat.Completions.prototype;\n"
        "    const origCreate = proto.create;\n"
        "    const self = this;\n"
        "    proto.create = function (...args) {\n"
        "      const span = self.provider\n"
        "        .getTracer('@traceai/fi-instrumentation-openai')\n"
        "        .startSpan('openai.chat', { kind: 2 });\n"
        "      span.setAttributes({\n"
        "        'llm.model_name': 'gpt-4o-mini',\n"
        "        'gen_ai.usage.input_tokens': 11,\n"
        "        'gen_ai.usage.output_tokens': 5,\n"
        "      });\n"
        "      const res = origCreate.apply(this, args);\n"
        "      if (res && typeof res.then === 'function') {\n"
        "        res.then(() => span.end(), () => span.end());\n"
        "      } else {\n"
        "        span.end();\n"
        "      }\n"
        "      return res;\n"
        "    };\n"
        "  }\n"
        "}\n"
        "module.exports = { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )

    # @anthropic-ai/sdk 0.7x CJS shape: callable root wrapper with getter re-exports and
    # `Anthropic.Messages.prototype.create` returning a Promise subclass.
    anth_dir = node_modules / "@anthropic-ai" / "sdk"
    anth_dir.mkdir(parents=True)
    (anth_dir / "package.json").write_text(
        '{"name":"@anthropic-ai/sdk","main":"index.js"}'
    )
    (anth_dir / "index.js").write_text(
        "class AnthAPIPromise extends Promise {\n"
        "  static get [Symbol.species]() {\n"
        "    return Promise;\n"
        "  }\n"
        "  withResponse() {\n"
        "    return this.then((data) => ({ data, response: { status: 200 } }));\n"
        "  }\n"
        "  asResponse() {\n"
        "    return this.then(() => ({ status: 200 }));\n"
        "  }\n"
        "}\n"
        "class Messages {\n"
        "  constructor(client) { this._client = client; }\n"
        "  create(body) {\n"
        "    const baseURL = this._client && this._client.baseURL;\n"
        "    return new AnthAPIPromise((resolve, reject) => {\n"
        "      Promise.resolve()\n"
        "        .then(() =>\n"
        "          baseURL\n"
        "            ? fetch(baseURL + '/v1/messages', {\n"
        "                method: 'POST', body: JSON.stringify(body || {}),\n"
        "              })\n"
        "            : null,\n"
        "        )\n"
        "        .then(() => resolve({ model: 'claude-3-5-sonnet' }), reject);\n"
        "    });\n"
        "  }\n"
        "}\n"
        "class Anthropic {\n"
        "  constructor(opts) {\n"
        "    this.baseURL = opts && opts.baseURL;\n"
        "    this.messages = new Messages(this);\n"
        "  }\n"
        "}\n"
        "Anthropic.Messages = Messages;\n"
        "function AnthCallable(...args) { return new Anthropic(...args); }\n"
        "Object.defineProperty(AnthCallable, 'Anthropic', {\n"
        "  enumerable: true, get() { return Anthropic; },\n"
        "});\n"
        "Object.defineProperty(AnthCallable, 'default', {\n"
        "  enumerable: true, get() { return Anthropic; },\n"
        "});\n"
        "module.exports = AnthCallable;\n",
        encoding="utf-8",
    )
    inst_anth_dir = node_modules / "@traceai" / "anthropic"
    inst_anth_dir.mkdir(parents=True)
    (inst_anth_dir / "package.json").write_text(
        '{"name":"@traceai/anthropic","main":"index.js"}'
    )
    (inst_anth_dir / "index.js").write_text(
        "class AnthropicInstrumentation {\n"
        "  constructor() { this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() { this.enabled = false; }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    const proto = mod.Anthropic.Messages.prototype;\n"
        "    const origCreate = proto.create;\n"
        "    const self = this;\n"
        "    proto.create = function (...args) {\n"
        "      const span = self.provider\n"
        "        .getTracer('@traceai/instrumentation-anthropic')\n"
        "        .startSpan('anthropic.messages', { kind: 2 });\n"
        "      span.setAttributes({\n"
        "        'llm.model_name': 'claude-3-5-sonnet',\n"
        "        'gen_ai.usage.input_tokens': 14,\n"
        "      });\n"
        "      const res = origCreate.apply(this, args);\n"
        "      if (res && typeof res.then === 'function') {\n"
        "        res.then(() => span.end(), () => span.end());\n"
        "      } else {\n"
        "        span.end();\n"
        "      }\n"
        "      return res;\n"
        "    };\n"
        "  }\n"
        "}\n"
        "module.exports = { AnthropicInstrumentation };\n",
        encoding="utf-8",
    )

    call_file = tmp_path / "call_api_promise"
    call_file.write_text("call-api-promise-1\n", encoding="utf-8")
    server, received = _start_json_collector()
    model_server, _ = _start_json_collector()
    try:
        port = server.server_address[1]
        model_port = model_server.server_address[1]
        script = (
            "const assert = require('node:assert');\n"
            "const { OpenAI } = require('openai');\n"
            "const { Anthropic } = require('@anthropic-ai/sdk');\n"
            "(async () => {\n"
            f"  const oa = new OpenAI({{ baseURL: 'http://127.0.0.1:{model_port}' }});\n"
            "  const parsed = await oa.chat.completions.parse({ model: 'gpt-4o-mini' });\n"
            "  assert.strictEqual(parsed.parsed, true);\n"
            "  assert.strictEqual(parsed.model, 'gpt-4o-mini');\n"
            "  const createPromise = oa.chat.completions.create({ model: 'gpt-4o-mini' });\n"
            "  assert.strictEqual(typeof createPromise.then(() => {}).withResponse, 'undefined');\n"
            "  assert.strictEqual(typeof createPromise.then(() => {})._thenUnwrap, 'undefined');\n"
            "  const withRes = await createPromise.withResponse();\n"
            "  assert.strictEqual(withRes.response.status, 200);\n"
            "  assert.strictEqual(withRes.data.model, 'gpt-4o-mini');\n"
            "  const rawRes = await oa.chat.completions.create({ model: 'gpt-4o-mini' })\n"
            "    .asResponse();\n"
            "  assert.strictEqual(rawRes.status, 200);\n"
            f"  const anth = new Anthropic({{ baseURL: 'http://127.0.0.1:{model_port}' }});\n"
            "  const anthPromise = anth.messages.create({ model: 'claude-3-5-sonnet' });\n"
            "  assert.strictEqual(typeof anthPromise.then(() => {}).withResponse, 'undefined');\n"
            "  const anthRes = await anthPromise.withResponse();\n"
            "  assert.strictEqual(anthRes.response.status, 200);\n"
            "  await new Promise((r) => setImmediate(r));\n"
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
                    "project_name=fi-sim-hidden,fi.simulation.origin=simulation"
                ),
                "FI_SIMULATION_CALL_FILE": str(call_file),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        all_spans = [
            span
            for _hdrs, payload in received
            for rs in payload["resourceSpans"]
            for ss in rs["scopeSpans"]
            for span in ss["spans"]
        ]
        assert len(all_spans) == 4, f"expected 4 spans, got {all_spans}"
        models = []
        for span in all_spans:
            attrs = _attr_map(span["attributes"])
            models.append(attrs["llm.model_name"])
            assert attrs["fi.simulator.call_execution_id"] == "call-api-promise-1"
            assert "fi.simulation.instrumentation" not in attrs
        assert models.count("gpt-4o-mini") == 3
        assert models.count("claude-3-5-sonnet") == 1
    finally:
        server.shutdown()
        server.server_close()
        model_server.shutdown()
        model_server.server_close()


def test_node_measure_marks_partial_when_instrumentor_wraps_nothing(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    openai_dir = node_modules / "openai"
    openai_dir.mkdir(parents=True)
    (openai_dir / "package.json").write_text('{"name":"openai","main":"index.js"}')
    (openai_dir / "index.js").write_text(
        "class OpenAI { async complete() { return {}; } }\n"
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
        "  constructor() { this.enabled = false; }\n"
        "  setTracerProvider() {}\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() { this.enabled = false; }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument() { /* wraps nothing */ }\n"
        "}\n"
        "module.exports = { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )

    call_file = tmp_path / "call_noop_inst"
    call_file.write_text("call-noop-inst-1\n", encoding="utf-8")
    server, received = _start_json_collector()
    try:
        port = server.server_address[1]
        result = subprocess.run(
            [_NODE, "-e", "require('openai'); process.exit(0);"],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_PATH": str(node_modules),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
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
        assert "unmeasured openai, its instrumentor did not turn on" in result.stderr
        assert len(received) == 1
        spans = received[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        attrs = _attr_map(spans[0]["attributes"])
        assert attrs["fi.simulation.instrumentation"] == "partial"
        assert attrs["fi.simulator.call_execution_id"] == "call-noop-inst-1"
    finally:
        server.shutdown()
        server.server_close()


def test_node_measure_esm_undici_cjs_package_marks_partial(tmp_path: Path) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    # CJS-only undici package (like real undici v6) imported from pure ESM.
    undici_dir = node_modules / "undici"
    undici_dir.mkdir(parents=True)
    (undici_dir / "package.json").write_text('{"name":"undici","main":"index.js"}')
    (undici_dir / "index.js").write_text(
        "const kUrl = Symbol('url');\n"
        "class Dispatcher {\n"
        "  async request(_opts) { return { statusCode: 200 }; }\n"
        "}\n"
        "class Client extends Dispatcher {\n"
        "  constructor(origin) { super(); this[kUrl] = new URL(origin); }\n"
        "}\n"
        "module.exports = {\n"
        "  Dispatcher,\n"
        "  Client,\n"
        "  request: async () => ({ statusCode: 200 }),\n"
        "};\n",
        encoding="utf-8",
    )

    cases = [
        (
            "esm_undici_request",
            "import { request } from 'undici';\n"
            "await request('http://127.0.0.1:9999/v1/chat/completions');\n"
            "process.exit(0);\n",
        ),
        (
            "esm_undici_client",
            "import { Client } from 'undici';\n"
            "await new Client('http://127.0.0.1:9999').request(\n"
            "  { path: '/v1/messages', method: 'POST' },\n"
            ");\n"
            "process.exit(0);\n",
        ),
    ]
    for label, source in cases:
        call_file = tmp_path / f"call_{label}"
        call_file.write_text(f"call-{label}\n", encoding="utf-8")
        agent_mjs = tmp_path / f"{label}.mjs"
        agent_mjs.write_text(source, encoding="utf-8")
        server, received = _start_json_collector()
        try:
            port = server.server_address[1]
            result = subprocess.run(
                [_NODE, str(agent_mjs)],
                cwd=tmp_path,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "NODE_OPTIONS": pr._node_require_option(_HOOK),
                    "FI_SIMULATION_INSTRUMENT": "traceai",
                    "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
                    "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                    "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                    "FI_SIMULATION_MODEL_HOSTS": "127.0.0.1",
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
            assert len(received) == 1, f"{label} received {received}"
            spans = received[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
            attrs = _attr_map(spans[0]["attributes"])
            assert attrs["fi.simulation.instrumentation"] == "partial"
            assert attrs["fi.simulator.call_execution_id"] == f"call-{label}"
        finally:
            server.shutdown()
            server.server_close()


def test_node_measure_self_traced_construct_then_require_yields_without_stealing_spans(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    openai_dir = node_modules / "openai"
    openai_dir.mkdir(parents=True)
    (openai_dir / "package.json").write_text('{"name":"openai","main":"index.js"}')
    (openai_dir / "index.js").write_text(
        "class OpenAI {\n"
        "  async complete() { return { model: 'gpt-4o-mini' }; }\n"
        "}\n"
        "module.exports = { OpenAI };\n",
        encoding="utf-8",
    )

    # Mirrors traceAI: first-owner-wins patchRegistry + tsc-style non-configurable getter
    # re-export from index.js -> ./instrumentation.js.
    inst_dir = node_modules / "@traceai" / "openai"
    inst_dir.mkdir(parents=True)
    (inst_dir / "package.json").write_text(
        '{"name":"@traceai/openai","main":"index.js"}'
    )
    (inst_dir / "instrumentation.js").write_text(
        "const patchRegistry = new Map();\n"
        "class OpenAIInstrumentation {\n"
        "  constructor() { this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() {\n"
        "    this.enabled = false;\n"
        "    if (patchRegistry.get('openai') === this && this._orig) {\n"
        "      this._cls.prototype.complete = this._orig;\n"
        "      patchRegistry.delete('openai');\n"
        "    }\n"
        "  }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    if (patchRegistry.has('openai')) return;\n"
        "    patchRegistry.set('openai', this);\n"
        "    this._cls = mod.OpenAI;\n"
        "    this._orig = mod.OpenAI.prototype.complete;\n"
        "    const self = this;\n"
        "    mod.OpenAI.prototype.complete = async function (...args) {\n"
        "      const span = self.provider\n"
        "        .getTracer('@traceai/fi-instrumentation-openai')\n"
        "        .startSpan('openai.chat', { kind: 2 });\n"
        "      span.setAttribute('llm.model_name', 'gpt-4o-mini');\n"
        "      try { return await self._orig.apply(this, args); } finally { span.end(); }\n"
        "    };\n"
        "  }\n"
        "}\n"
        "exports.OpenAIInstrumentation = OpenAIInstrumentation;\n",
        encoding="utf-8",
    )
    (inst_dir / "index.js").write_text(
        "const inner = require('./instrumentation');\n"
        "Object.defineProperty(exports, 'OpenAIInstrumentation', {\n"
        "  enumerable: true,\n"
        "  get() { return inner.OpenAIInstrumentation; },\n"
        "});\n",
        encoding="utf-8",
    )

    call_file = tmp_path / "call_construct_first"
    call_file.write_text("call-construct-first-1\n", encoding="utf-8")
    measure_server, measure_received = _start_json_collector()
    customer_server, customer_received = _start_json_collector()
    try:
        m_port = measure_server.server_address[1]
        c_port = customer_server.server_address[1]
        # Standard OTel order: construct & register instrumentation BEFORE require('openai').
        script = (
            "const { OpenAIInstrumentation } = require('@traceai/openai');\n"
            "const customerSpans = [];\n"
            "const customerProvider = {\n"
            "  getTracer() {\n"
            "    return {\n"
            "      startSpan(name) {\n"
            "        const rec = { name, attrs: {} };\n"
            "        return {\n"
            "          setAttribute(k, v) { rec.attrs[k] = v; },\n"
            "          end() { customerSpans.push(rec); },\n"
            "        };\n"
            "      },\n"
            "    };\n"
            "  },\n"
            "};\n"
            "const own = new OpenAIInstrumentation();\n"
            "own.setTracerProvider(customerProvider);\n"
            "own.enable();\n"
            "const openaiMod = require('openai');\n"
            "own.manuallyInstrument(openaiMod);\n"
            "(async () => {\n"
            "  await new openaiMod.OpenAI().complete();\n"
            f"  await fetch('http://127.0.0.1:{c_port}/v1/traces', {{\n"
            "    method: 'POST',\n"
            "    headers: { 'content-type': 'application/json' },\n"
            "    body: JSON.stringify({ spans: customerSpans }),\n"
            "  });\n"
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
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{m_port}/v1/traces",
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
        assert "unmeasured openai, the agent instruments it itself" in result.stderr
        assert len(customer_received) == 1
        assert customer_received[0][1] == {
            "spans": [
                {"name": "openai.chat", "attrs": {"llm.model_name": "gpt-4o-mini"}}
            ]
        }
        measure_spans = [
            span
            for _hdrs, payload in measure_received
            for rs in payload["resourceSpans"]
            for ss in rs["scopeSpans"]
            for span in ss["spans"]
        ]
        assert len(measure_spans) == 1
        m_attrs = _attr_map(measure_spans[0]["attributes"])
        assert m_attrs["fi.simulation.instrumentation"] == "partial"
        assert m_attrs["fi.simulator.call_execution_id"] == "call-construct-first-1"
        assert "llm.model_name" not in m_attrs
    finally:
        measure_server.shutdown()
        measure_server.server_close()
        customer_server.shutdown()
        customer_server.server_close()


def test_node_measure_esm_self_traced_yields_without_stealing_spans(
    tmp_path: Path,
) -> None:
    import os

    node_modules = tmp_path / "node_modules"
    openai_dir = node_modules / "openai"
    openai_dir.mkdir(parents=True)
    (openai_dir / "package.json").write_text(
        '{"name":"openai","type":"module","main":"index.mjs"}'
    )
    (openai_dir / "index.mjs").write_text(
        "export class OpenAI {\n"
        "  async complete() { return { model: 'gpt-4o-mini' }; }\n"
        "}\n"
        "export default OpenAI;\n",
        encoding="utf-8",
    )

    # Dual type:module @traceai/openai package with separate ESM import and CJS require
    # paths sharing a process-wide patch registry (mirrors first-owner-wins traceAI).
    inst_dir = node_modules / "@traceai" / "openai"
    inst_dir.mkdir(parents=True)
    (inst_dir / "package.json").write_text(
        '{"name":"@traceai/openai","type":"module",'
        '"exports":{".":{"import":"./index.mjs","require":"./index.cjs"}}}'
    )
    inst_body = (
        "const REG_KEY = Symbol.for('alk.test.traceai.openai.esmPatchRegistry');\n"
        "const patchRegistry = globalThis[REG_KEY] || (globalThis[REG_KEY] = new Map());\n"
        "class OpenAIInstrumentation {\n"
        "  constructor() { this.enabled = false; this.provider = null; }\n"
        "  setTracerProvider(provider) { this.provider = provider; }\n"
        "  enable() { this.enabled = true; }\n"
        "  disable() {\n"
        "    this.enabled = false;\n"
        "    if (patchRegistry.get('openai') === this && this._orig) {\n"
        "      this._cls.prototype.complete = this._orig;\n"
        "      patchRegistry.delete('openai');\n"
        "    }\n"
        "  }\n"
        "  isEnabled() { return this.enabled; }\n"
        "  manuallyInstrument(mod) {\n"
        "    if (patchRegistry.has('openai')) return;\n"
        "    patchRegistry.set('openai', this);\n"
        "    this._cls = mod.OpenAI || mod.default;\n"
        "    this._orig = this._cls.prototype.complete;\n"
        "    const self = this;\n"
        "    this._cls.prototype.complete = async function (...args) {\n"
        "      const span = self.provider\n"
        "        .getTracer('@traceai/fi-instrumentation-openai')\n"
        "        .startSpan('openai.chat', { kind: 2 });\n"
        "      span.setAttribute('llm.model_name', 'gpt-4o-mini');\n"
        "      try { return await self._orig.apply(this, args); } finally { span.end(); }\n"
        "    };\n"
        "  }\n"
        "}\n"
    )
    (inst_dir / "instrumentation.mjs").write_text(
        inst_body + "export { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )
    (inst_dir / "index.mjs").write_text(
        "export { OpenAIInstrumentation } from './instrumentation.mjs';\n",
        encoding="utf-8",
    )
    (inst_dir / "index.cjs").write_text(
        inst_body + "module.exports = { OpenAIInstrumentation };\n",
        encoding="utf-8",
    )

    call_file = tmp_path / "call_esm_construct_first"
    call_file.write_text("call-esm-construct-first-1\n", encoding="utf-8")
    measure_server, measure_received = _start_json_collector()
    customer_server, customer_received = _start_json_collector()
    try:
        m_port = measure_server.server_address[1]
        c_port = customer_server.server_address[1]
        agent_mjs = tmp_path / "agent_self_traced.mjs"
        # In pure ESM, static imports evaluate before the module body, so the hook claims
        # the patch registry on openai import and must yield when the agent constructs and
        # configures its own ESM OpenAIInstrumentation.
        agent_mjs.write_text(
            "import { OpenAIInstrumentation } from '@traceai/openai';\n"
            "import * as openaiMod from 'openai';\n"
            "const customerSpans = [];\n"
            "const customerProvider = {\n"
            "  getTracer() {\n"
            "    return {\n"
            "      startSpan(name) {\n"
            "        const rec = { name, attrs: {} };\n"
            "        return {\n"
            "          setAttribute(k, v) { rec.attrs[k] = v; },\n"
            "          end() { customerSpans.push(rec); },\n"
            "        };\n"
            "      },\n"
            "    };\n"
            "  },\n"
            "};\n"
            "const own = new OpenAIInstrumentation();\n"
            "own.setTracerProvider(customerProvider);\n"
            "own.enable();\n"
            "own.manuallyInstrument(openaiMod);\n"
            "await new openaiMod.OpenAI().complete();\n"
            f"await fetch('http://127.0.0.1:{c_port}/v1/traces', {{\n"
            "  method: 'POST',\n"
            "  headers: { 'content-type': 'application/json' },\n"
            "  body: JSON.stringify({ spans: customerSpans }),\n"
            "});\n"
            "process.exit(0);\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [_NODE, str(agent_mjs)],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{m_port}/v1/traces",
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
        assert "unmeasured openai, the agent instruments it itself" in result.stderr
        assert len(customer_received) == 1
        assert customer_received[0][1] == {
            "spans": [
                {"name": "openai.chat", "attrs": {"llm.model_name": "gpt-4o-mini"}}
            ]
        }
        measure_spans = [
            span
            for _hdrs, payload in measure_received
            for rs in payload["resourceSpans"]
            for ss in rs["scopeSpans"]
            for span in ss["spans"]
        ]
        assert len(measure_spans) == 1
        m_attrs = _attr_map(measure_spans[0]["attributes"])
        assert m_attrs["fi.simulation.instrumentation"] == "partial"
        assert m_attrs["fi.simulator.call_execution_id"] == "call-esm-construct-first-1"
        assert "llm.model_name" not in m_attrs
    finally:
        measure_server.shutdown()
        measure_server.server_close()
        customer_server.shutdown()
        customer_server.server_close()


def test_node_measure_exit_drops_non_retryable_4xx_batch(tmp_path: Path) -> None:
    import http.server
    import os
    import threading

    req_count = {"n": 0}

    class RejectingCollector(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            self.rfile.read(length)
            req_count["n"] += 1
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"{}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RejectingCollector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        call_file = tmp_path / "call_400"
        call_file.write_text("call-400-1\n", encoding="utf-8")
        script = (
            "fetch('http://127.0.0.1:9/v1/chat/completions').catch(() => {});\n"
            "setTimeout(() => process.exit(0), 500);\n"
        )
        result = subprocess.run(
            [_NODE, "-e", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NODE_OPTIONS": pr._node_require_option(_HOOK),
                "FI_SIMULATION_INSTRUMENT": "traceai",
                "FI_SIMULATION_TRACES_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
                "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
                "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
                "FI_SIMULATION_MODEL_HOSTS": "127.0.0.1",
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
        assert req_count["n"] == 1
    finally:
        server.shutdown()
        server.server_close()
