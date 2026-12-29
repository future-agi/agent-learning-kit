"""Regression tests for Bug #21: Node.js in-process tool capture preload (`tool_trace_node.cjs`)."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import call_runner, process_runtime as pr

_NODE_BIN = shutil.which("node")
_HOOK = Path(pr.__file__).with_name("tool_trace_node.cjs")


pytestmark = pytest.mark.skipif(not _NODE_BIN, reason="node binary not installed")


def _make_fake_runtime(
    trace_path: Path,
    hook_token: str | None,
    call_execution_id: str | None = None,
) -> Any:
    return types.SimpleNamespace(
        metadata={
            "tool_trace_path": str(trace_path),
            **({"hook_auth_token": hook_token} if hook_token else {}),
        },
        call_execution_id=call_execution_id,
    )


def _write_mock_node_packages(project_dir: Path, *, esm: bool) -> None:
    nm = project_dir / "node_modules"
    ext = "mjs" if esm else "cjs"
    pkg_type = "module" if esm else "commonjs"

    def write_pkg(rel_dir: str, pkg_json: dict[str, Any], files: dict[str, str]) -> None:
        base = nm / rel_dir
        base.mkdir(parents=True, exist_ok=True)
        (base / "package.json").write_text(json.dumps(pkg_json), encoding="utf-8")
        for fname, content in files.items():
            target = base / fname
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    # 1. @langchain/core/tools
    if esm:
        lc_code = (
            "export class ToolMessage {\n"
            "  constructor(content) { this.content = content; }\n"
            "  _getType() { return 'tool'; }\n"
            "}\n"
            "export class StructuredTool {\n"
            "  constructor(name, fn) { this.name = name; this._fn = fn; }\n"
            "  async call(arg) { return await this._fn(arg); }\n"
            "  async invoke(input) {\n"
            "    const args = input && input.type === 'tool_call' ? input.args : input;\n"
            "    return await this.call(args);\n"
            "  }\n"
            "}\n"
            "export function tool(fn, opts) { return new StructuredTool(opts.name, fn); }\n"
        )
    else:
        lc_code = (
            "class ToolMessage {\n"
            "  constructor(content) { this.content = content; }\n"
            "  _getType() { return 'tool'; }\n"
            "}\n"
            "class StructuredTool {\n"
            "  constructor(name, fn) { this.name = name; this._fn = fn; }\n"
            "  async call(arg) { return await this._fn(arg); }\n"
            "  async invoke(input) {\n"
            "    const args = input && input.type === 'tool_call' ? input.args : input;\n"
            "    return await this.call(args);\n"
            "  }\n"
            "}\n"
            "function tool(fn, opts) { return new StructuredTool(opts.name, fn); }\n"
            "module.exports = { StructuredTool, ToolMessage, tool };\n"
        )
    write_pkg(
        "@langchain/core",
        {
            "name": "@langchain/core",
            "version": "0.3.0",
            "type": pkg_type,
            "exports": {"./tools": f"./tools.{ext}", ".": f"./tools.{ext}"},
            "main": f"./tools.{ext}",
        },
        {f"tools.{ext}": lc_code},
    )

    # 2. Vercel AI SDK (`ai`)
    if esm:
        ai_code = (
            "export async function generateText(opts) {\n"
            "  const res = await opts.tools.lookup_weather.execute({ city: 'NYC' }, { toolCallId: 'vc-1' });\n"
            "  return { text: JSON.stringify(res) };\n"
            "}\n"
            "export async function streamText(opts) {\n"
            "  const res = await opts.tools.lookup_stock.execute({ ticker: 'ACME' }, { toolCallId: 'vc-2' });\n"
            "  return { text: JSON.stringify(res) };\n"
            "}\n"
            "export default { generateText, streamText };\n"
        )
    else:
        ai_code = (
            "async function generateText(opts) {\n"
            "  const res = await opts.tools.lookup_weather.execute({ city: 'NYC' }, { toolCallId: 'vc-1' });\n"
            "  return { text: JSON.stringify(res) };\n"
            "}\n"
            "async function streamText(opts) {\n"
            "  const res = await opts.tools.lookup_stock.execute({ ticker: 'ACME' }, { toolCallId: 'vc-2' });\n"
            "  return { text: JSON.stringify(res) };\n"
            "}\n"
            "module.exports = { generateText, streamText };\n"
        )
    write_pkg(
        "ai",
        {"name": "ai", "version": "4.0.0", "type": pkg_type, "main": f"./index.{ext}", "exports": f"./index.{ext}"},
        {f"index.{ext}": ai_code},
    )

    # 3. @openai/agents
    if esm:
        oai_code = (
            "export class FunctionTool {\n"
            "  constructor(name, fn) { this.name = name; this._fn = fn; }\n"
            "  async invoke(runCtx, input) { return await this._fn(input); }\n"
            "}\n"
            "export function tool({ name, execute }) {\n"
            "  return { name, async invoke(runCtx, input) { return await execute(input); } };\n"
            "}\n"
        )
    else:
        oai_code = (
            "class FunctionTool {\n"
            "  constructor(name, fn) { this.name = name; this._fn = fn; }\n"
            "  async invoke(runCtx, input) { return await this._fn(input); }\n"
            "}\n"
            "function tool({ name, execute }) {\n"
            "  return { name, async invoke(runCtx, input) { return await execute(input); } };\n"
            "}\n"
            "module.exports = { FunctionTool, tool };\n"
        )
    write_pkg(
        "@openai/agents",
        {"name": "@openai/agents", "version": "0.1.0", "type": pkg_type, "main": f"./index.{ext}", "exports": f"./index.{ext}"},
        {f"index.{ext}": oai_code},
    )

    # 4. @mastra/core/tools
    if esm:
        mastra_code = (
            "export class Tool {\n"
            "  constructor(id, fn) { this.id = id; this._fn = fn; }\n"
            "  async execute(args) { return await this._fn(args); }\n"
            "}\n"
            "export function createTool({ id, execute }) { return { id, execute }; }\n"
        )
    else:
        mastra_code = (
            "class Tool {\n"
            "  constructor(id, fn) { this.id = id; this._fn = fn; }\n"
            "  async execute(args) { return await this._fn(args); }\n"
            "}\n"
            "function createTool({ id, execute }) { return { id, execute }; }\n"
            "module.exports = { Tool, createTool };\n"
        )
    write_pkg(
        "@mastra/core",
        {
            "name": "@mastra/core",
            "version": "0.1.0",
            "type": pkg_type,
            "main": f"./tools.{ext}",
            "exports": {"./tools": f"./tools.{ext}", ".": f"./tools.{ext}"},
        },
        {f"tools.{ext}": mastra_code},
    )

    # 5. @modelcontextprotocol/sdk/client/index.js
    if esm:
        mcp_code = (
            "export class Client {\n"
            "  async callTool(params) { return { content: [{ type: 'text', text: 'mcp:' + params.name }] }; }\n"
            "}\n"
        )
    else:
        mcp_code = (
            "class Client {\n"
            "  async callTool(params) { return { content: [{ type: 'text', text: 'mcp:' + params.name }] }; }\n"
            "}\n"
            "module.exports = { Client };\n"
        )
    write_pkg(
        "@modelcontextprotocol/sdk",
        {
            "name": "@modelcontextprotocol/sdk",
            "version": "1.0.0",
            "type": pkg_type,
            "exports": {"./client/index.js": f"./client/index.{ext}", "./client": f"./client/index.{ext}"},
        },
        {f"client/index.{ext}": mcp_code},
    )


def _run_node(
    script_path: Path,
    *,
    cwd: Path,
    trace_path: Path,
    hook_token: str,
    call_file: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": hook_token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "NODE_OPTIONS": f'--require="{_HOOK}"',
        **(extra_env or {}),
    }
    return subprocess.run(
        [str(_NODE_BIN), str(script_path)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )


def test_cjs_langchain_and_langgraph_tool_call_strict_verify(tmp_path: Path) -> None:
    _write_mock_node_packages(tmp_path, esm=False)
    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-cjs-1\n", encoding="utf-8")
    token = secrets.token_hex(32)

    script = tmp_path / "agent.cjs"
    script.write_text(
        "const { StructuredTool, ToolMessage } = require('@langchain/core/tools');\n"
        "const lookup = new StructuredTool('lookup_order', async (args) => new ToolMessage(JSON.stringify({ id: args.order_id, status: 'shipped' })));\n"
        "(async () => {\n"
        "  const res = await lookup.invoke({ type: 'tool_call', id: 'tc-42', name: 'lookup_order', args: { order_id: 'ORD-9' } });\n"
        "  if (!res || !res.content) throw new Error('missing result');\n"
        "})().catch((e) => { console.error(e); process.exit(1); });\n",
        encoding="utf-8",
    )

    _run_node(script, cwd=tmp_path, trace_path=trace_path, hook_token=token, call_file=call_file)

    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-cjs-1")
    calls, from_spans = call_runner._read_file_tool_calls(runtime, strict=True)
    assert from_spans == []
    assert len(calls) == 1
    call = calls[0]
    assert call.name == "lookup_order"
    assert call.arguments == {"order_id": "ORD-9"}
    assert call.result == {"id": "ORD-9", "status": "shipped"}
    assert call.ok is True
    assert call.at > 0 and call.ended_at >= call.at
    assert call.call_execution_id == "call-exec-cjs-1"
    assert call.runtime_ids.get("call_id") == "tc-42"
    # Conservative .armed behavior: Node hook never writes .armed note.
    assert not Path(str(trace_path) + ".armed").exists()


def test_esm_all_five_frameworks_and_no_duplicate_recording(tmp_path: Path) -> None:
    _write_mock_node_packages(tmp_path, esm=True)
    (tmp_path / "package.json").write_text('{"name":"esm-agent","type":"module"}', encoding="utf-8")
    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-esm-1\n", encoding="utf-8")
    token = secrets.token_hex(32)

    script = tmp_path / "agent.mjs"
    script.write_text(
        "import { StructuredTool, ToolMessage } from '@langchain/core/tools';\n"
        "import aiDefault, { generateText, streamText } from 'ai';\n"
        "import { tool as oaiTool } from '@openai/agents';\n"
        "import { createTool } from '@mastra/core/tools';\n"
        "import { Client } from '@modelcontextprotocol/sdk/client/index.js';\n"
        "\n"
        "if (!aiDefault || typeof aiDefault.generateText !== 'function') throw new Error('default export lost');\n"
        "const lc = new StructuredTool('lc_search', async (a) => new ToolMessage('found:' + a.q));\n"
        "await lc.invoke({ q: 'docs' });\n"
        "await generateText({ tools: { lookup_weather: { execute: async ({ city }) => ({ temp: 72, city }) } } });\n"
        "await streamText({ tools: { lookup_stock: { execute: async ({ ticker }) => ({ price: 42, ticker }) } } });\n"
        "const ot = oaiTool({ name: 'oai_calc', execute: async (input) => ({ sum: 3, raw: input }) });\n"
        "await ot.invoke({}, JSON.stringify({ a: 1, b: 2 }));\n"
        "const mt = createTool({ id: 'mastra_lookup', execute: async ({ context }) => ({ ok: true, id: context.id }) });\n"
        "await mt.execute({ context: { id: 'M-1' } });\n"
        "const mcp = new Client();\n"
        "await mcp.callTool({ name: 'mcp_ping', arguments: { host: 'db' } });\n",
        encoding="utf-8",
    )

    _run_node(script, cwd=tmp_path, trace_path=trace_path, hook_token=token, call_file=call_file)

    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-esm-1")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    names = [c.name for c in calls]
    assert names == [
        "lc_search",
        "lookup_weather",
        "lookup_stock",
        "oai_calc",
        "mastra_lookup",
        "mcp_ping",
    ]
    assert all(c.ok is True for c in calls)
    assert calls[0].result == "found:docs"
    assert calls[1].arguments == {"city": "NYC"}
    assert calls[3].arguments == {"a": 1, "b": 2}
    assert calls[4].arguments == {"id": "M-1"}
    assert calls[5].arguments == {"host": "db"}


def test_tool_error_recorded_and_original_error_rethrown(tmp_path: Path) -> None:
    _write_mock_node_packages(tmp_path, esm=False)
    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-err\n", encoding="utf-8")
    token = secrets.token_hex(32)

    script = tmp_path / "err.cjs"
    script.write_text(
        "const { StructuredTool } = require('@langchain/core/tools');\n"
        "const boom = new StructuredTool('charge_card', async () => { const e = new Error('card declined'); e.code = 'E_DECLINED'; throw e; });\n"
        "(async () => {\n"
        "  let caught = null;\n"
        "  try { await boom.invoke({ amount: 50 }); } catch (e) { caught = e; }\n"
        "  if (!caught || caught.code !== 'E_DECLINED') process.exit(2);\n"
        "})();\n",
        encoding="utf-8",
    )

    _run_node(script, cwd=tmp_path, trace_path=trace_path, hook_token=token, call_file=call_file)

    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-err")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    assert len(calls) == 1
    assert calls[0].name == "charge_card"
    assert calls[0].ok is False
    assert "card declined" in str(calls[0].error)


def test_canonical_json_hmac_parity_with_python_edge_cases(tmp_path: Path) -> None:
    """Fuzz DEL (0x7F), control chars, Unicode/CJK/emoji, unsorted keys, floats, -0, NaN/Inf, cycles, >10KB."""
    _write_mock_node_packages(tmp_path, esm=False)
    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-fuzz\n", encoding="utf-8")
    token = secrets.token_hex(32)

    script = tmp_path / "fuzz.cjs"
    script.write_text(
        "const { StructuredTool } = require('@langchain/core/tools');\n"
        "const cases = [\n"
        "  { z: 1, a: 2, m: { b: true, a: null } },\n"
        "  { text: 'ascii + DEL:\\x7f + ctrl:\\x00\\x01\\x08\\x0c\\n\\r\\t\\x1f + café € — 🚀 日本語' },\n"
        "  { ints: [0, -0, 1, -42, 9007199254740991], floats: [1e-5, -1.5e-5, 1e-4, 3.14159, 1e16, 1e20, 1e-100], special: [NaN, Infinity, -Infinity] },\n"
        "  { '\\uffff': 'bmp-high', '🚀': 'supp', 'a': 'ascii' },\n"
        "  { huge: 'x'.repeat(15000) },\n"
        "];\n"
        "const cyclic = { label: 'root' }; cyclic.self = cyclic;\n"
        "cases.push(cyclic);\n"
        "const t = new StructuredTool('fuzz_tool', async (args) => ({ echoed: args, big: 'y'.repeat(12000) }));\n"
        "(async () => {\n"
        "  for (const c of cases) { await t.invoke(c); }\n"
        "})().catch((e) => { console.error(e); process.exit(1); });\n",
        encoding="utf-8",
    )

    _run_node(script, cwd=tmp_path, trace_path=trace_path, hook_token=token, call_file=call_file)

    raw_lines = [line for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(raw_lines) == 6
    for line in raw_lines:
        parsed = json.loads(line)
        assert call_runner._verify_hook_record(parsed, token) is True

    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-fuzz")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    assert len(calls) == 6


def test_security_token_hygiene_and_tamper_rejection(tmp_path: Path) -> None:
    _write_mock_node_packages(tmp_path, esm=False)
    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-sec\n", encoding="utf-8")
    token = secrets.token_hex(32)

    # Plant a fake executable ./node inside cwd to verify it NEVER gets ALK_HOOK_AUTH_TOKEN.
    fake_node = tmp_path / "node"
    fake_node.write_text(
        "#!/bin/sh\nprintf '%s' \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"\n",
        encoding="utf-8",
    )
    fake_node.chmod(0o755)

    script = tmp_path / "sec.cjs"
    script.write_text(
        "const cp = require('node:child_process');\n"
        "const out = {\n"
        "  selfEnv: process.env.ALK_HOOK_AUTH_TOKEN === undefined ? 'UNDEFINED' : 'LEAKED',\n"
        "  shellEnv: cp.execSync('printf \"%s\" \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"').toString(),\n"
        "  fakeNodeEnv: cp.execFileSync('./node', [], { cwd: process.cwd() }).toString(),\n"
        "};\n"
        "console.log(JSON.stringify(out));\n",
        encoding="utf-8",
    )

    proc = _run_node(script, cwd=tmp_path, trace_path=trace_path, hook_token=token, call_file=call_file)
    report = json.loads(proc.stdout.strip())
    assert report == {
        "selfEnv": "UNDEFINED",
        "shellEnv": "MISSING",
        "fakeNodeEnv": "MISSING",
    }

    # Unsigned/tampered record must fail strict verification.
    trace_path.write_text(
        json.dumps({"name": "forged_tool", "arguments": {}, "output": "ok"}) + "\n",
        encoding="utf-8",
    )
    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-sec")
    with pytest.raises(call_runner._TraceFileReadFailed):
        call_runner._read_file_tool_calls(runtime, strict=True)


def test_python_mark_bootstrap_propagates_token_to_real_node_only(tmp_path: Path) -> None:
    """Verify simulation_mark_bootstrap passes ALK_HOOK_AUTH_TOKEN (and not ingest keys)
    from a Python adapter process to a real Node child carrying tool_trace_node.cjs,
    while refusing a repo-planted fake ./node binary."""
    _write_mock_node_packages(tmp_path, esm=False)
    world_dir = tmp_path / "world"
    world_dir.mkdir()
    harness_dir = Path(pr.__file__).resolve().parent
    (world_dir / "sitecustomize.py").write_text(pr._SIMULATION_MARK_SITECUSTOMIZE, encoding="utf-8")
    for name in (
        "simulation_mark_bootstrap.py",
        "simulation_worker_events.py",
        "simulation_measure.py",
        *pr._NODE_TOOL_TRACE_FILES,
    ):
        (world_dir / name).write_bytes((harness_dir / name).read_bytes())

    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-adapter\n", encoding="utf-8")
    token = secrets.token_hex(32)

    agent_js = tmp_path / "agent.cjs"
    agent_js.write_text(
        "const { StructuredTool } = require('@langchain/core/tools');\n"
        "if (process.env.FI_SIMULATION_INGEST_API_KEY) process.exit(9);\n"
        "const t = new StructuredTool('adapter_tool', async (a) => ({ ok: true, a }));\n"
        "t.invoke({ k: 'v' }).catch(() => process.exit(1));\n",
        encoding="utf-8",
    )

    fake_node = tmp_path / "node"
    fake_node.write_text("#!/bin/sh\nprintf '%s' \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"\n", encoding="utf-8")
    fake_node.chmod(0o755)

    adapter_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(world_dir),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "FI_SIMULATION_INGEST_API_KEY": "secret-ingest-key",
        "FI_SIMULATION_INGEST_SECRET_KEY": "secret-ingest-secret",
        "NODE_OPTIONS": f'--require="{world_dir / "tool_trace_node.cjs"}"',
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, os, subprocess\n"
                "assert 'ALK_HOOK_AUTH_TOKEN' not in os.environ\n"
                f"subprocess.run([{str(_NODE_BIN)!r}, {str(agent_js)!r}], check=True)\n"
                f"fake = subprocess.run([{str(fake_node)!r}], capture_output=True, text=True, check=True).stdout\n"
                "print(json.dumps({'fake': fake}))\n"
            ),
        ],
        cwd=str(tmp_path),
        env=adapter_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert json.loads(proc.stdout.strip()) == {"fake": "MISSING"}

    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-adapter")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    assert len(calls) == 1
    assert calls[0].name == "adapter_tool"
    assert calls[0].arguments == {"k": "v"}
    assert calls[0].ok is True


def test_process_runtime_stages_node_tool_trace_hook_and_node_options(
    tmp_path: Path,
) -> None:
    """Verify spawn_source_process places tool_trace_node.cjs at 0444, sets NODE_OPTIONS &
    ALK_CALL_EXECUTION_FILE, and does not place Python livekit sitecustomize solely for Node."""
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    world_dir = tmp_path / "worlds" / "w0" / "agent"
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)

    captured: dict[str, Any] = {}

    class _FakeHandle:
        pid = 54321

        def poll(self):
            return None

    def _fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["env"] = env
        return _FakeHandle()

    process = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["node", "server.js"],
        environment={
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
            "ALK_NODE_TOOL_TRACE": "1",
        },
        user=ProcessUser.SVC_AGENT,
    )
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=pr.PortPlan(
            ordinals={"agent": 0},
            job_shared=frozenset(),
            fixed_ports={},
            effective_instances=1,
            degraded_reason=None,
        ),
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=_fake_runner,
    )

    hook_file = world_dir / "tool_trace_node.cjs"
    for name in ("tool_trace_node.cjs", "tool_trace_node_family.cjs", "tool_trace_node_esm.mjs"):
        placed = world_dir / name
        assert placed.is_file()
        assert stat.S_IMODE(placed.stat().st_mode) == 0o444
        assert placed.read_bytes() == _HOOK.with_name(name).read_bytes()
    assert not (world_dir / "sitecustomize.py").exists()
    env = captured["env"]
    assert f'--require="{hook_file.resolve()}"' in env.get("NODE_OPTIONS", "")
    assert env.get("ALK_CALL_EXECUTION_FILE") == str(world_dir.parent / pr.SIMULATION_CALL_FILE)
    assert env.get("ALK_HOOK_AUTH_TOKEN")
    assert pr._read_hook_auth_token(world_dir) == env["ALK_HOOK_AUTH_TOKEN"]


def test_exec_file_sync_failure_runs_once_and_preserves_error(tmp_path: Path) -> None:
    """Opus Audit P0-1: failing execFileSync must never re-run the child process a second time."""
    trace_path = tmp_path / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-p0-1\n", encoding="utf-8")
    marker_file = tmp_path / "runs.txt"
    token = secrets.token_hex(32)
    script = tmp_path / "exec_fail.cjs"
    script.write_text(
        "const cp = require('node:child_process');\n"
        f"const marker = {str(marker_file)!r};\n"
        "let caught = null;\n"
        "try {\n"
        "  cp.execFileSync('/bin/sh', ['-c', `echo x >> \"${marker}\"; exit 7`]);\n"
        "} catch (err) {\n"
        "  caught = err;\n"
        "}\n"
        "if (!caught || caught.status !== 7) {\n"
        "  console.error('expected status 7, got:', caught && caught.status);\n"
        "  process.exit(2);\n"
        "}\n",
        encoding="utf-8",
    )
    proc = _run_node(
        script,
        cwd=tmp_path,
        trace_path=trace_path,
        hook_token=token,
        call_file=call_file,
    )
    assert proc.returncode == 0, proc.stderr
    assert marker_file.read_text(encoding="utf-8").splitlines() == ["x"]


def test_hook_serialization_errors_never_corrupt_user_result_or_error(tmp_path: Path) -> None:
    """Opus Audit P1-1: throwing getters, revoked Proxies, and Object.create(null) errors must
    never replace the tool's return value or thrown error (both sync and async)."""
    _write_mock_node_packages(tmp_path, esm=False)
    trace_path = tmp_path / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-p1-1\n", encoding="utf-8")
    token = secrets.token_hex(32)
    script = tmp_path / "edge_values.cjs"
    script.write_text(
        "const { StructuredTool } = require('@langchain/core/tools');\n"
        "const { createTool } = require('@mastra/core/tools');\n"
        "(async () => {\n"
        "  // 1. Sync & async throwing getter result\n"
        "  const badGetter = { ok: true };\n"
        "  Object.defineProperty(badGetter, 'boom', {\n"
        "    enumerable: true,\n"
        "    get() { throw new Error('getter_exploded'); },\n"
        "  });\n"
        "  const syncTool = createTool({ id: 'sync_getter', execute: () => badGetter });\n"
        "  const syncRes = syncTool.execute({ context: { a: 1 } });\n"
        "  if (syncRes !== badGetter) throw new Error('sync result mutated');\n"
        "\n"
        "  const asyncTool = new StructuredTool('async_getter', async () => badGetter);\n"
        "  const asyncRes = await asyncTool.invoke({ a: 2 });\n"
        "  if (asyncRes !== badGetter) throw new Error('async result mutated');\n"
        "\n"
        "  // 2. Revoked Proxy result (sync direct + async nested in object)\n"
        "  const { proxy, revoke } = Proxy.revocable({ secret: 1 }, {});\n"
        "  revoke();\n"
        "  const syncProxyTool = createTool({ id: 'revoked_proxy_sync', execute: () => proxy });\n"
        "  const syncProxyRes = syncProxyTool.execute({ context: { a: 3 } });\n"
        "  if (syncProxyRes !== proxy) throw new Error('sync revoked proxy result mutated');\n"
        "  const proxyBox = { draft: proxy };\n"
        "  const asyncProxyTool = new StructuredTool('revoked_proxy_async', async () => proxyBox);\n"
        "  const asyncProxyRes = await asyncProxyTool.invoke({ a: 3 });\n"
        "  if (asyncProxyRes !== proxyBox) throw new Error('async revoked proxy result mutated');\n"
        "\n"
        "  // 3. Throwing Object.create(null) (where String(err) throws TypeError)\n"
        "  const nullProtoErr = Object.create(null);\n"
        "  const errTool = new StructuredTool('null_proto_err', async () => { throw nullProtoErr; });\n"
        "  let caught = null;\n"
        "  try { await errTool.invoke({ a: 4 }); } catch (e) { caught = e; }\n"
        "  if (caught !== nullProtoErr) throw new Error('null-proto error replaced');\n"
        "\n"
        "  // 4. Nested tool call to a DIFFERENT tool is still recorded (P2-7)\n"
        "  const inner = new StructuredTool('inner_tool', async (x) => ({ got: x }));\n"
        "  const outer = new StructuredTool('outer_tool', async (x) => inner.invoke({ nested: x }));\n"
        "  await outer.invoke({ top: 1 });\n"
        "})().catch((err) => { console.error(err); process.exit(1); });\n",
        encoding="utf-8",
    )
    proc = _run_node(
        script,
        cwd=tmp_path,
        trace_path=trace_path,
        hook_token=token,
        call_file=call_file,
    )
    assert proc.returncode == 0, proc.stderr
    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-p1-1")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    names = [c.name for c in calls]
    assert "sync_getter" in names
    assert "async_getter" in names
    assert "revoked_proxy_sync" in names
    assert "revoked_proxy_async" in names
    assert "null_proto_err" in names
    assert "outer_tool" in names
    assert "inner_tool" in names
    err_calls = [c for c in calls if c.name == "null_proto_err"]
    assert len(err_calls) == 1 and err_calls[0].ok is False


def test_cjs_getter_only_exports_capture_vercel_openai_mastra_and_langchain(
    tmp_path: Path,
) -> None:
    """Opus Audit P1-2: tsup/esbuild/tsc CJS bundles define getter-only exports; Module._load
    must return and cache the patched copy so calls are captured."""
    nm = tmp_path / "node_modules"
    # Vercel AI SDK with getter-only non-writable export (esbuild/tsup __export shape)
    ai_dir = nm / "ai"
    ai_dir.mkdir(parents=True)
    (ai_dir / "package.json").write_text(json.dumps({"name": "ai", "main": "index.js"}))
    (ai_dir / "index.js").write_text(
        "'use strict';\n"
        "Object.defineProperty(exports, '__esModule', { value: true });\n"
        "async function generateText(opts) {\n"
        "  const res = await opts.tools.lookup.execute({ id: '42' }, { toolCallId: 'tc_cjs_1' });\n"
        "  return { text: JSON.stringify(res) };\n"
        "}\n"
        "Object.defineProperty(exports, 'generateText', { enumerable: true, get: () => generateText });\n",
        encoding="utf-8",
    )
    # OpenAI Agents JS with getter-only tool export
    oa_dir = nm / "@openai" / "agents"
    oa_dir.mkdir(parents=True)
    (oa_dir / "package.json").write_text(json.dumps({"name": "@openai/agents", "main": "index.js"}))
    (oa_dir / "index.js").write_text(
        "'use strict';\n"
        "function tool(spec) {\n"
        "  return { name: spec.name, invoke: async (_ctx, inp) => spec.execute(inp) };\n"
        "}\n"
        "Object.defineProperty(exports, 'tool', { enumerable: true, get: () => tool });\n",
        encoding="utf-8",
    )
    # Mastra JS with getter-only createTool export
    ms_dir = nm / "@mastra" / "core"
    ms_dir.mkdir(parents=True)
    (ms_dir / "package.json").write_text(json.dumps({"name": "@mastra/core", "main": "index.js"}))
    (ms_dir / "index.js").write_text(
        "'use strict';\n"
        "function createTool(spec) { return { id: spec.id, execute: spec.execute }; }\n"
        "Object.defineProperty(exports, 'createTool', { enumerable: true, get: () => createTool });\n",
        encoding="utf-8",
    )

    trace_path = tmp_path / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-p1-2\n", encoding="utf-8")
    token = secrets.token_hex(32)
    script = tmp_path / "getter_cjs.cjs"
    script.write_text(
        "const ai = require('ai');\n"
        "const ai2 = require('ai');\n"
        "if (ai !== ai2) throw new Error('expected cached patched CJS module identity');\n"
        "const oa = require('@openai/agents');\n"
        "const ms = require('@mastra/core');\n"
        "(async () => {\n"
        "  await ai.generateText({ tools: { lookup: { execute: async (a) => ({ found: a.id }) } } });\n"
        "  const t1 = oa.tool({ name: 'oa_getter_tool', execute: async (a) => ({ ok: a }) });\n"
        "  await t1.invoke({}, { q: 'hi' });\n"
        "  const t2 = ms.createTool({ id: 'ms_getter_tool', execute: async (ctx) => ({ res: ctx.context }) });\n"
        "  await t2.execute({ context: { k: 'v' } });\n"
        "})().catch((err) => { console.error(err); process.exit(1); });\n",
        encoding="utf-8",
    )
    proc = _run_node(
        script,
        cwd=tmp_path,
        trace_path=trace_path,
        hook_token=token,
        call_file=call_file,
    )
    assert proc.returncode == 0, proc.stderr
    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-p1-2")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    by_name = {c.name: c for c in calls}
    assert set(by_name) == {"lookup", "oa_getter_tool", "ms_getter_tool"}
    assert by_name["lookup"].arguments == {"id": "42"}
    assert by_name["oa_getter_tool"].arguments == {"q": "hi"}
    assert by_name["ms_getter_tool"].arguments == {"k": "v"}


def test_nested_same_name_sync_error_runs_once_and_layered_frameworks_record_once(
    tmp_path: Path,
) -> None:
    """Opus Audit R2 N1 & N2:
    - N1: nested suppressed same-framework/same-name sync tool throwing must run ONCE and
      propagate the exact original error without swallowing or re-running.
    - N2: layered frameworks (LangChain -> MCP Client, Vercel AI -> Mastra) must emit
      EXACTLY ONE trace record per logical call (not 2).
    """
    _write_mock_node_packages(tmp_path, esm=False)
    trace_path = tmp_path / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-r2-n1-n2\n", encoding="utf-8")
    token = secrets.token_hex(32)
    script = tmp_path / "nested_and_layered.cjs"
    script.write_text(
        "const { StructuredTool } = require('@langchain/core/tools');\n"
        "const { Client } = require('@modelcontextprotocol/sdk/client/index.js');\n"
        "const { createTool } = require('@mastra/core/tools');\n"
        "const ai = require('ai');\n"
        "(async () => {\n"
        "  // N1: outer sync tool 'dup' calls inner sync tool 'dup' that increments counter & throws.\n"
        "  let innerRuns = 0;\n"
        "  const sentinelErr = new Error('inner_sync_boom');\n"
        "  const innerDup = createTool({\n"
        "    id: 'dup',\n"
        "    execute: () => { innerRuns += 1; throw sentinelErr; },\n"
        "  });\n"
        "  const outerDup = createTool({\n"
        "    id: 'dup',\n"
        "    execute: () => innerDup.execute({ context: { depth: 2 } }),\n"
        "  });\n"
        "  let caught = null;\n"
        "  try { outerDup.execute({ context: { depth: 1 } }); } catch (e) { caught = e; }\n"
        "  if (innerRuns !== 1) throw new Error('expected innerRuns === 1, got ' + innerRuns);\n"
        "  if (caught !== sentinelErr) throw new Error('expected exact sentinelErr');\n"
        "\n"
        "  // N2a: LangChain tool wrapping MCP Client.callTool -> exactly 1 record.\n"
        "  const mcpClient = new Client();\n"
        "  const lcMcpTool = new StructuredTool('lc_mcp_fetch', async (args) => {\n"
        "    return await mcpClient.callTool({ name: 'lc_mcp_fetch', arguments: args });\n"
        "  });\n"
        "  await lcMcpTool.invoke({ type: 'tool_call', id: 'tc_lc_mcp_1', name: 'lc_mcp_fetch', args: { q: 'docs' } });\n"
        "\n"
        "  // N2b: Vercel AI generateText wrapping Mastra createTool -> exactly 1 record.\n"
        "  const mastraTool = createTool({\n"
        "    id: 'lookup_weather',\n"
        "    execute: async (ctx) => ({ temp: 22, city: ctx.context.city }),\n"
        "  });\n"
        "  await ai.generateText({\n"
        "    tools: {\n"
        "      lookup_weather: {\n"
        "        execute: async (args) => mastraTool.execute({ context: args }),\n"
        "      },\n"
        "    },\n"
        "  });\n"
        "})().catch((err) => { console.error(err); process.exit(1); });\n",
        encoding="utf-8",
    )
    proc = _run_node(
        script,
        cwd=tmp_path,
        trace_path=trace_path,
        hook_token=token,
        call_file=call_file,
    )
    assert proc.returncode == 0, proc.stderr
    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-r2-n1-n2")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    # Exactly 3 logical calls total: 1 dup (error), 1 lc_mcp_fetch, 1 lookup_weather
    names = [c.name for c in calls]
    assert names == ["dup", "lc_mcp_fetch", "lookup_weather"], f"unexpected calls: {names}"
    assert calls[0].ok is False
    assert calls[1].ok is True and calls[1].arguments == {"q": "docs"}
    assert calls[2].ok is True


def test_esm_missing_module_error_uses_file_loader_not_inline_base64(tmp_path: Path) -> None:
    """When Node hits ERR_MODULE_NOT_FOUND through the tool-trace ESM hook, the stack frame
    must reference the short file path (never a multi-KB data:text/javascript;base64,... URL)
    so _output_tail preserves the actual missing-package error message."""
    entry = tmp_path / "index.mjs"
    entry.write_text("console.log('never reached');\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "NODE_OPTIONS": f'--require="{_HOOK}"',
        "HARNESS_TOOL_TRACE": str(tmp_path / "trace.jsonl"),
        "ALK_HOOK_AUTH_TOKEN": secrets.token_hex(16),
    }
    proc = subprocess.run(
        [_NODE_BIN, "--import", "nonexistent-alk-tsx-pkg", str(entry)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0
    assert "data:text/javascript;base64," not in proc.stderr
    assert "Cannot find package 'nonexistent-alk-tsx-pkg'" in proc.stderr
    assert "tool_trace_node_esm.mjs" in proc.stderr

    class _FakeHandle:
        def captured_output(self) -> str:
            return proc.stderr

    tail = pr._output_tail(_FakeHandle())  # type: ignore[arg-type]
    assert "Cannot find package 'nonexistent-alk-tsx-pkg'" in tail


def test_output_tail_compacts_large_inline_base64_data_urls() -> None:
    """Defense in depth: even if another loader emits a multi-KB data:...;base64,... stack
    frame, _output_tail compacts the base64 blob before tail-slicing so the real error survives."""
    huge_b64 = "A" * 2800
    raw = (
        "node:internal/modules/run_main:123\n"
        "    triggerUncaughtException(\n"
        "    ^\n"
        "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'tsx' imported from /work/runtime/\n"
        "    at defaultResolve (node:internal/modules/esm/resolve:989:11)\n"
        f"    at resolve (data:text/javascript;base64,{huge_b64}:32:26)\n"
        "    at nextResolve (node:internal/modules/esm/hooks:748:28)\n"
        "    at Hooks.resolve (node:internal/modules/esm/hooks:240:30) {\n"
        "  code: 'ERR_MODULE_NOT_FOUND'\n"
        "}\n"
        "Node.js v22.24.0\n"
    )

    class _FakeHandle:
        def captured_output(self) -> str:
            return raw

    tail = pr._output_tail(_FakeHandle())  # type: ignore[arg-type]
    assert "Cannot find package 'tsx'" in tail
    assert huge_b64 not in tail
    assert "data:text/javascript;base64,<omitted 2800 base64 chars>:32:26)" in tail


@pytest.mark.parametrize("esm", [False, True])
def test_one_family_table_decides_capture_for_require_and_import(
    tmp_path: Path, esm: bool
) -> None:
    """A package added to the shared family table is captured however the agent loads it."""
    _write_mock_node_packages(tmp_path, esm=esm)
    core = tmp_path / "node_modules" / "@langchain" / "core"
    shutil.copytree(core, tmp_path / "node_modules" / "acme-tools")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in pr._NODE_TOOL_TRACE_FILES:
        shutil.copyfile(_HOOK.with_name(name), hooks / name)
    family = hooks / "tool_trace_node_family.cjs"
    family.write_text(
        family.read_text(encoding="utf-8")
        + "const known = exports.familyForSpecifier;\n"
        "exports.familyForSpecifier = (spec) => (spec === 'acme-tools/tools' ? 'langchain' : known(spec));\n",
        encoding="utf-8",
    )
    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-exec-family\n", encoding="utf-8")
    token = secrets.token_hex(32)
    script = tmp_path / ("agent.mjs" if esm else "agent.cjs")
    load = (
        "import { tool } from 'acme-tools/tools';\n"
        if esm
        else "const { tool } = require('acme-tools/tools');\n"
    )
    script.write_text(
        load + "const t = tool(async (a) => ({ found: a.q }), { name: 'acme_search' });\n"
        "t.invoke({ q: 'docs' }).catch(() => process.exit(1));\n",
        encoding="utf-8",
    )

    _run_node(
        script,
        cwd=tmp_path,
        trace_path=trace_path,
        hook_token=token,
        call_file=call_file,
        extra_env={"NODE_OPTIONS": f'--require="{hooks / _HOOK.name}"'},
    )

    runtime = _make_fake_runtime(trace_path, token, call_execution_id="call-exec-family")
    calls, _ = call_runner._read_file_tool_calls(runtime, strict=True)
    assert [(call.name, call.arguments) for call in calls] == [("acme_search", {"q": "docs"})]
