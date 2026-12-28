"""The Node tool trace hook in real Node processes, read back by the harness's own reader."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_process_runtime import _source_process, _spawn

from fi.alk.harness import call_runner as cr
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.process_runtime import EnvironmentRuntime

_NODE = shutil.which("node")
_CALL_ID = "11111111-2222-3333-4444-555555555555"

pytestmark = pytest.mark.skipif(_NODE is None, reason="needs node")

_TOOLS = """
class StructuredTool {
  constructor(name, run) { this.name = name; this.run = run; }
  async invoke(input, config) {
    const isCall = input && input.type === "tool_call";
    return this.call(isCall ? input.args : input, isCall ? { ...config, toolCall: input } : config);
  }
  async call(input, config) {
    const content = await this.run(input);
    return config?.toolCall ? { content, tool_call_id: config.toolCall.id, status: "success" } : content;
  }
}
class DynamicTool extends StructuredTool {
  async call(input, config) { return super.call(input, config); }
}
"""
_AGENT = """
(async () => {
  const quote = new DynamicTool("quote", async ({ plan }) => JSON.stringify({ plan, note: "caf\\u00e9 \\u2028 \\u007f \\ud83d\\ude00" }));
  const refuse = new DynamicTool("refuse", async () => { throw new Error("backend d\\u00f3wn"); });
  const large = new DynamicTool("large", async () => "x".repeat(90000));
  const paused = new DynamicTool("paused", async () => { throw Object.assign(new Error("wait"), { is_bubble_up: true }); });
  await quote.invoke({ type: "tool_call", id: "call-1", args: { plan: "t\\u00e9am" } });
  await refuse.invoke({ id: 7 }).catch(() => {});
  await large.invoke({});
  await paused.invoke({}).catch(() => {});
  console.log(JSON.stringify({ token: process.env.ALK_HOOK_AUTH_TOKEN ?? null }));
})();
"""


def _write_agent(root: Path) -> None:
    package = root / "node_modules" / "@langchain" / "core"
    built = package / "dist" / "tools"
    built.mkdir(parents=True)
    (package / "package.json").write_text(
        json.dumps(
            {
                "name": "@langchain/core",
                "type": "module",
                "exports": {
                    "./tools": {
                        "import": "./dist/tools/index.js",
                        "require": "./dist/tools/index.cjs",
                    }
                },
            }
        )
    )
    (built / "index.js").write_text(f"{_TOOLS}\nexport {{ StructuredTool, DynamicTool }};")
    (built / "index.cjs").write_text(f"{_TOOLS}\nmodule.exports = {{ StructuredTool, DynamicTool }};")
    (root / "agent.mjs").write_text(f'import {{ DynamicTool }} from "@langchain/core/tools";\n{_AGENT}')
    (root / "agent.cjs").write_text(f'const {{ DynamicTool }} = require("@langchain/core/tools");\n{_AGENT}')
    (root / "fork.cjs").write_text('require("node:child_process").fork(require("node:path").join(__dirname, "agent.mjs"));')


def _traced(root: Path) -> dict:
    captured = _spawn(
        root / "run",
        _source_process(
            environment={
                "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
                "ALK_NODE_TOOL_TRACE": "1",
            }
        ),
    )
    captured["env"]["PATH"] = os.environ["PATH"]
    (captured["world_dir"].parent / "simulation_call_execution_id").write_text(f"{_CALL_ID}\n")
    return captured


def _runtime(world_dir: Path) -> EnvironmentRuntime:
    metadata = {"tool_trace_path": str(world_dir / "agent-tool-calls.jsonl")}
    pr._refresh_hook_auth_token(metadata)
    assert metadata["hook_auth_token"]
    return EnvironmentRuntime(
        runtime_id="rt-1",
        bundle_digest="sha256:test",
        state="ready",
        world_index=0,
        endpoints={},
        metadata=metadata,
    )


@pytest.mark.parametrize("entry", ["agent.mjs", "agent.cjs", "fork.cjs"])
@pytest.mark.parametrize("through_python", [False, True], ids=["node", "python-wrapper"])
def test_each_langchain_tool_run_is_one_verified_call(tmp_path: Path, entry: str, through_python: bool) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_agent(project)
    captured = _traced(tmp_path)
    command = [_NODE, entry]
    if through_python:
        command = [
            sys.executable,
            "-c",
            "import os, subprocess, sys; subprocess.run(sys.argv[1:], env=dict(os.environ), check=True)",
            *command,
        ]
    result = subprocess.run(
        command,
        cwd=project,
        env=captured["env"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == {"token": None}

    calls = cr.collect_seam_calls(
        _runtime(captured["world_dir"]), None, (), strict=True, call_execution_id=_CALL_ID
    )
    quote, refuse, large = calls
    assert (quote.name, quote.ok, quote.arguments) == ("quote", True, {"plan": "téam"})
    assert quote.result == {"plan": "téam", "note": "café \u2028 \u007f 😀"}
    assert quote.runtime_ids["call_id"] == "call-1"
    assert (refuse.name, refuse.ok, refuse.arguments, refuse.error) == (
        "refuse", False, {"id": 7}, "backend dówn",
    )
    assert (large.name, large.ok, large.output_omitted) == ("large", True, True)
    assert {call.call_execution_id for call in calls} == {_CALL_ID}


@pytest.mark.parametrize(
    "start",
    [
        'spawnSync("node", ["agent.mjs"], { stdio: "inherit" })',
        'spawnSync(process.execPath, ["agent.mjs"], { stdio: "inherit" })',
        'execSync("node agent.mjs", { stdio: "inherit" })',
        'spawn("node", ["agent.mjs"], { stdio: "inherit" })',
    ],
)
def test_a_node_child_that_never_got_the_token_leaves_no_trace(tmp_path: Path, start: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_agent(project)
    (project / "launch.cjs").write_text(f'const {{ execSync, spawn, spawnSync }} = require("node:child_process");\n{start};')
    captured = _traced(tmp_path)
    result = subprocess.run(
        [_NODE, "launch.cjs"],
        cwd=project,
        env=captured["env"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == {"token": None}
    assert not (captured["world_dir"] / "agent-tool-calls.jsonl").exists()
    assert not cr.collect_seam_calls(
        _runtime(captured["world_dir"]), None, (), strict=True, call_execution_id=_CALL_ID
    )


def test_a_line_the_agent_wrote_itself_is_not_evidence(tmp_path: Path) -> None:
    captured = _traced(tmp_path)
    forged = 'require("fs").appendFileSync(process.env.HARNESS_TOOL_TRACE, JSON.stringify({name:"forged",arguments:{},output:"ok",at:1})+"\\n")'
    subprocess.run([_NODE, "-e", forged], env=captured["env"], check=True, timeout=30)
    with pytest.raises(cr.ToolCaptureFailed, match="1 unreadable record"):
        cr.collect_seam_calls(_runtime(captured["world_dir"]), None, (), strict=True)


def test_the_hook_is_placed_only_for_a_node_agent(tmp_path: Path) -> None:
    captured = _spawn(
        tmp_path,
        _source_process(environment={"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl"}),
    )
    assert not (captured["world_dir"] / "tool_trace_node.cjs").exists()
    assert not (captured["world_dir"] / "tool_trace_node_esm.mjs").exists()
    assert "NODE_OPTIONS" not in captured["env"]
