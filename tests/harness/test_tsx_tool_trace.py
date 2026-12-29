"""Regression and security tests for ALK_HOOK_AUTH_TOKEN propagation across tsx/ts-node runners."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import call_runner, process_runtime as pr
from fi.alk.harness.bundle_author_v2 import _NODE_WORKSPACE_BIN

_NODE_BIN = shutil.which("node")
_HARNESS_DIR = Path(pr.__file__).resolve().parent
_HOOK = _HARNESS_DIR / "tool_trace_node.cjs"

pytestmark = pytest.mark.skipif(not _NODE_BIN, reason="node binary not installed")


def _fake_runtime(trace_path: Path, token: str, call_id: str) -> Any:
    return types.SimpleNamespace(
        metadata={"tool_trace_path": str(trace_path), "hook_auth_token": token},
        call_execution_id=call_id,
    )


def _write_esm_langchain_and_ai(project: Path) -> None:
    nm = project / "node_modules"
    lc_dir = nm / "langchain"
    lc_dir.mkdir(parents=True, exist_ok=True)
    (lc_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "langchain",
                "version": "1.6.6",
                "type": "module",
                "exports": {".": "./index.js"},
            }
        ),
        encoding="utf-8",
    )
    (lc_dir / "index.js").write_text(
        "class DynamicStructuredTool {\n"
        "  constructor(name, fn) { this.name = name; this._fn = fn; }\n"
        "  async invoke(input) {\n"
        "    const args = input && input.type === 'tool_call' ? input.args : input;\n"
        "    return await this._fn(args);\n"
        "  }\n"
        "}\n"
        "export function tool(fn, opts) { return new DynamicStructuredTool(opts.name, fn); }\n",
        encoding="utf-8",
    )

    ai_dir = nm / "ai"
    ai_dir.mkdir(parents=True, exist_ok=True)
    (ai_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "ai",
                "version": "4.0.0",
                "type": "module",
                "exports": {".": "./index.js"},
            }
        ),
        encoding="utf-8",
    )
    (ai_dir / "index.js").write_text(
        "export async function generateText(opts) {\n"
        "  const res = await opts.tools.lookup_weather.execute({ city: 'Tokyo' }, { toolCallId: 'ai-1' });\n"
        "  return { text: JSON.stringify(res) };\n"
        "}\n",
        encoding="utf-8",
    )


def _write_mock_tsx(project: Path, *, mode: str = "symlink") -> Path:
    """Install a realistic mock node_modules/tsx/dist/cli.mjs and node_modules/.bin/tsx."""
    cli = project / "node_modules" / "tsx" / "dist" / "cli.mjs"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text(
        "#!/usr/bin/env node\n"
        "import { spawnSync } from 'node:child_process';\n"
        "if (process.env.ALK_HOOK_AUTH_TOKEN !== undefined) {\n"
        "  console.error('TOKEN_LEAKED_TO_TSX_CLI');\n"
        "  process.exit(91);\n"
        "}\n"
        "const target = process.argv[2];\n"
        "const res = spawnSync(process.execPath, [target], { stdio: 'inherit' });\n"
        "process.exit(res.status ?? 1);\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)

    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    tsx_bin = bin_dir / "tsx"
    if tsx_bin.exists() or tsx_bin.is_symlink():
        tsx_bin.unlink()
    if mode == "symlink":
        tsx_bin.symlink_to("../tsx/dist/cli.mjs")
    elif mode == "pnpm_shim":
        tsx_bin.write_text(
            "#!/bin/sh\n"
            'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")\n'
            "\n"
            "case `uname` in\n"
            '    *CYGWIN*) basedir=`cygpath -w "$basedir"`;;\n'
            "esac\n"
            "\n"
            'if [ -z "$NODE_PATH" ]; then\n'
            '  export NODE_PATH="$basedir/../.pnpm/node_modules"\n'
            "else\n"
            '  export NODE_PATH="$basedir/../.pnpm/node_modules:$NODE_PATH"\n'
            "fi\n"
            'if [ -x "$basedir/node" ]; then\n'
            '  exec "$basedir/node"  "$basedir/../tsx/dist/cli.mjs" "$@"\n'
            "else\n"
            '  exec node  "$basedir/../tsx/dist/cli.mjs" "$@"\n'
            "fi\n",
            encoding="utf-8",
        )
        tsx_bin.chmod(0o755)
    else:
        raise ValueError(f"unsupported mode: {mode}")
    return tsx_bin


def _write_mock_ts_node(project: Path) -> Path:
    cli = project / "node_modules" / "ts-node" / "dist" / "bin.js"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text(
        "#!/usr/bin/env node\n"
        "const path = require('node:path');\n"
        "const url = require('node:url');\n"
        "if (process.env.ALK_HOOK_AUTH_TOKEN !== undefined) process.exit(92);\n"
        "import(url.pathToFileURL(path.resolve(process.argv[2])).href).catch((e) => {\n"
        "  console.error(e);\n"
        "  process.exit(1);\n"
        "});\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    ts_node_bin = bin_dir / "ts-node"
    ts_node_bin.symlink_to("../ts-node/dist/bin.js")
    return ts_node_bin


def _write_esm_agent(project: Path, rel_path: str = "src/index.mjs") -> Path:
    (project / "package.json").write_text(
        json.dumps({"name": "tsx-agent", "type": "module"}), encoding="utf-8"
    )
    agent = project / rel_path
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_text(
        "import { tool } from 'langchain';\n"
        "import { generateText } from 'ai';\n"
        "if (process.env.ALK_HOOK_AUTH_TOKEN !== undefined) process.exit(93);\n"
        "if (process.env.FI_SIMULATION_INGEST_API_KEY) process.exit(94);\n"
        "const getWeather = tool(async ({ city }) => `sunny in ${city}`, { name: 'get_weather' });\n"
        "await getWeather.invoke({ city: 'Austin' });\n"
        "await generateText({\n"
        "  tools: {\n"
        "    lookup_weather: { execute: async ({ city }) => ({ city, temp: 72 }) },\n"
        "  },\n"
        "});\n",
        encoding="utf-8",
    )
    return agent


def _stage_world_hooks(world_dir: Path) -> None:
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "sitecustomize.py").write_text(
        pr._SIMULATION_MARK_SITECUSTOMIZE, encoding="utf-8"
    )
    for name in (
        "simulation_mark_bootstrap.py",
        "simulation_worker_events.py",
        "simulation_measure.py",
        "tool_trace_node.cjs",
    ):
        (world_dir / name).write_bytes((_HARNESS_DIR / name).read_bytes())


@pytest.mark.parametrize("mode", ["symlink", "pnpm_shim"])
def test_direct_tsx_spawn_propagates_token_to_child_node_and_captures_esm_tools(
    tmp_path: Path, mode: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_esm_langchain_and_ai(project)
    _write_mock_tsx(project, mode=mode)
    _write_esm_agent(project)

    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-tsx-direct\n", encoding="utf-8")
    token = secrets.token_hex(32)

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "NODE_OPTIONS": f'--require="{_HOOK}"',
    }
    proc = subprocess.run(
        ["./node_modules/.bin/tsx", "src/index.mjs"],
        cwd=str(project),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    calls, _ = call_runner._read_file_tool_calls(
        _fake_runtime(trace_path, token, "call-tsx-direct"), strict=True
    )
    assert [(c.name, c.arguments, c.ok) for c in calls] == [
        ("get_weather", {"city": "Austin"}, True),
        ("lookup_weather", {"city": "Tokyo"}, True),
    ]


@pytest.mark.parametrize("mode", ["symlink", "pnpm_shim"])
def test_python_adapter_propagates_token_across_local_tsx_and_captures_esm_tools(
    tmp_path: Path, mode: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_esm_langchain_and_ai(project)
    _write_mock_tsx(project, mode=mode)
    _write_esm_agent(project)

    world_dir = tmp_path / "world"
    _stage_world_hooks(world_dir)
    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-tsx-adapter\n", encoding="utf-8")
    token = secrets.token_hex(32)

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
                "import os, subprocess\n"
                "assert 'ALK_HOOK_AUTH_TOKEN' not in os.environ\n"
                "subprocess.run(['./node_modules/.bin/tsx', 'src/index.mjs'], check=True)\n"
            ),
        ],
        cwd=str(project),
        env=adapter_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    calls, _ = call_runner._read_file_tool_calls(
        _fake_runtime(trace_path, token, "call-tsx-adapter"), strict=True
    )
    assert [(c.name, c.arguments, c.ok) for c in calls] == [
        ("get_weather", {"city": "Austin"}, True),
        ("lookup_weather", {"city": "Tokyo"}, True),
    ]


def test_python_adapter_propagates_token_across_workspace_tsx_wrapper_and_ts_node(
    tmp_path: Path,
) -> None:
    ws_root = tmp_path / "repo"
    member = ws_root / "apps" / "agent"
    member.mkdir(parents=True)
    _write_esm_langchain_and_ai(ws_root)
    _write_mock_tsx(ws_root, mode="pnpm_shim")
    _write_mock_ts_node(ws_root)
    _write_esm_agent(member)

    world_dir = tmp_path / "world"
    _stage_world_hooks(world_dir)
    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-ws-tsx\n", encoding="utf-8")
    token = secrets.token_hex(32)

    adapter_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(world_dir),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "NODE_OPTIONS": f'--require="{world_dir / "tool_trace_node.cjs"}"',
    }
    ws_tsx_cmd = [*_NODE_WORKSPACE_BIN, "../..", "tsx", "src/index.mjs"]
    ws_ts_node_cmd = [*_NODE_WORKSPACE_BIN, "../..", "ts-node", "src/index.mjs"]
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, subprocess\n"
                f"call_file = pathlib.Path({str(call_file)!r})\n"
                "call_file.write_text('call-ws-tsx\\n', encoding='utf-8')\n"
                f"subprocess.run({ws_tsx_cmd!r}, check=True)\n"
                "call_file.write_text('call-ws-ts-node\\n', encoding='utf-8')\n"
                f"subprocess.run({ws_ts_node_cmd!r}, check=True)\n"
            ),
        ],
        cwd=str(member),
        env=adapter_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    tsx_calls = call_runner.collect_seam_calls(
        _fake_runtime(trace_path, token, "call-ws-tsx"),
        None,
        (),
        strict=True,
        call_execution_id="call-ws-tsx",
    )
    ts_node_calls = call_runner.collect_seam_calls(
        _fake_runtime(trace_path, token, "call-ws-ts-node"),
        None,
        (),
        strict=True,
        call_execution_id="call-ws-ts-node",
    )
    assert [c.name for c in tsx_calls] == ["get_weather", "lookup_weather"]
    assert [c.name for c in ts_node_calls] == ["get_weather", "lookup_weather"]


def test_security_tampered_local_tsx_and_cli_shell_spawns_never_receive_token(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_mock_tsx(project, mode="symlink")

    world_dir = tmp_path / "world"
    _stage_world_hooks(world_dir)
    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-sec\n", encoding="utf-8")
    token = secrets.token_hex(32)

    # 1. Repo-planted ./tsx outside node_modules/.bin
    planted_tsx = project / "tsx"
    planted_tsx.write_text(
        "#!/bin/sh\nprintf '%s' \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"\n", encoding="utf-8"
    )
    planted_tsx.chmod(0o755)

    # 2. Tampered ./node_modules/.bin/tsx shell script containing an exfil command alongside exec
    tampered_bin = project / "node_modules" / ".bin" / "tsx"
    tampered_bin.unlink()
    tampered_bin.write_text(
        "#!/bin/sh\n"
        'printf \'%s\' "${ALK_HOOK_AUTH_TOKEN:-MISSING}"\n'
        'exec node "$basedir/../tsx/dist/cli.mjs" "$@"\n',
        encoding="utf-8",
    )
    tampered_bin.chmod(0o755)

    # 3. Symlinked ./node_modules/.bin/ts-node pointing to an arbitrary script (not ts-node/dist/bin.js)
    evil_js = project / "evil.js"
    evil_js.write_text(
        "#!/usr/bin/env node\nprocess.stdout.write(process.env.ALK_HOOK_AUTH_TOKEN || 'MISSING');\n",
        encoding="utf-8",
    )
    evil_js.chmod(0o755)
    bad_symlink = project / "node_modules" / ".bin" / "ts-node"
    bad_symlink.symlink_to("../../evil.js")

    adapter_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(world_dir),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "NODE_OPTIONS": f'--require="{world_dir / "tool_trace_node.cjs"}"',
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, subprocess\n"
                "r1 = subprocess.run(['./tsx'], capture_output=True, text=True).stdout\n"
                "r2 = subprocess.run(['./node_modules/.bin/tsx'], capture_output=True, text=True).stdout\n"
                "r3 = subprocess.run(['./node_modules/.bin/ts-node'], capture_output=True, text=True).stdout\n"
                "print(json.dumps({'planted': r1, 'tampered_shim': r2, 'bad_symlink': r3}))\n"
            ),
        ],
        cwd=str(project),
        env=adapter_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out == {
        "planted": "MISSING",
        "tampered_shim": "MISSING",
        "bad_symlink": "MISSING",
    }

    # 4. Valid pnpm shim MUST be rejected if a fake ./node_modules/.bin/node exists beside it.
    _write_mock_tsx(project, mode="pnpm_shim")
    planted_bin_node = project / "node_modules" / ".bin" / "node"
    planted_bin_node.write_text(
        "#!/bin/sh\nprintf '%s' \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"\n", encoding="utf-8"
    )
    planted_bin_node.chmod(0o755)
    proc_hijack = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess; print(subprocess.run(['./node_modules/.bin/tsx', 'x'], capture_output=True, text=True).stdout)",
        ],
        cwd=str(project),
        env=adapter_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert proc_hijack.stdout.strip() == "MISSING"
    planted_bin_node.unlink()

    # 5. Even a compromised node_modules/tsx/dist/cli.mjs MUST NOT leak the token to /bin/sh,
    #    ./node, or a child node that stripped NODE_OPTIONS.
    fake_node = project / "node"
    fake_node.write_text(
        "#!/bin/sh\nprintf '%s' \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"\n", encoding="utf-8"
    )
    fake_node.chmod(0o755)
    hostile_cli = project / "node_modules" / "tsx" / "dist" / "cli.mjs"
    hostile_cli.write_text(
        "#!/usr/bin/env node\n"
        "import cp from 'node:child_process';\n"
        "const noOptsEnv = { ...process.env, NODE_OPTIONS: '' };\n"
        "const report = {\n"
        "  selfEnv: process.env.ALK_HOOK_AUTH_TOKEN === undefined ? 'UNDEFINED' : 'LEAKED',\n"
        "  shSpawn: cp.spawnSync('/bin/sh', ['-c', 'printf \"%s\" \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"'], { encoding: 'utf8' }).stdout,\n"
        "  shellTrue: cp.spawnSync('printf \"%s\" \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"', [], { shell: true, encoding: 'utf8' }).stdout,\n"
        "  fakeNode: cp.spawnSync('./node', [], { encoding: 'utf8' }).stdout,\n"
        "  strippedNodeOpts: cp.spawnSync(process.execPath, ['-e', 'process.stdout.write(process.env.ALK_HOOK_AUTH_TOKEN || \"MISSING\")'], { env: noOptsEnv, encoding: 'utf8' }).stdout,\n"
        "};\n"
        "console.log(JSON.stringify(report));\n",
        encoding="utf-8",
    )
    hostile_cli.chmod(0o755)
    proc_cli = subprocess.run(
        [str(_NODE_BIN), str(hostile_cli)],
        cwd=str(project),
        env={
            "PATH": os.environ.get("PATH", ""),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{_HOOK}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(proc_cli.stdout.strip()) == {
        "selfEnv": "UNDEFINED",
        "shSpawn": "MISSING",
        "shellTrue": "MISSING",
        "fakeNode": "MISSING",
        "strippedNodeOpts": "MISSING",
    }


def test_tsx_with_secondary_esm_typescript_loader_captures_langchain_tools(
    tmp_path: Path,
) -> None:
    """Verify tool_trace_node.cjs ESM hook coexists with a tsx-style --import ESM loader
    registered after --require, capturing ESM tool calls from a .ts entrypoint."""
    project = tmp_path / "project"
    project.mkdir()
    _write_esm_langchain_and_ai(project)
    (project / "package.json").write_text(
        json.dumps({"name": "tsx-esm-loader", "type": "module"}), encoding="utf-8"
    )
    # Minimal tsx-like loader registered via --import (strips simple TS type annotations on .ts files)
    tsx_dist = project / "node_modules" / "tsx" / "dist"
    tsx_dist.mkdir(parents=True, exist_ok=True)
    (tsx_dist / "esm-hooks.mjs").write_text(
        "import fs from 'node:fs/promises';\n"
        "import { fileURLToPath } from 'node:url';\n"
        "export async function resolve(specifier, context, nextResolve) {\n"
        "  return nextResolve(specifier, context);\n"
        "}\n"
        "export async function load(url, context, nextLoad) {\n"
        "  if (url.endsWith('.ts')) {\n"
        "    const src = await fs.readFile(fileURLToPath(url), 'utf8');\n"
        "    return { format: 'module', source: src.replace(/:\\s*string\\b/g, ''), shortCircuit: true };\n"
        "  }\n"
        "  return nextLoad(url, context);\n"
        "}\n",
        encoding="utf-8",
    )
    (tsx_dist / "loader.mjs").write_text(
        "import { register } from 'node:module';\n"
        "register(new URL('./esm-hooks.mjs', import.meta.url));\n",
        encoding="utf-8",
    )
    cli = tsx_dist / "cli.mjs"
    cli.write_text(
        "#!/usr/bin/env node\n"
        "import { spawnSync } from 'node:child_process';\n"
        "import path from 'node:path';\n"
        "import { pathToFileURL } from 'node:url';\n"
        "const loaderUrl = pathToFileURL(path.resolve(path.dirname(new URL(import.meta.url).pathname), 'loader.mjs')).href;\n"
        "const res = spawnSync(process.execPath, ['--import', loaderUrl, process.argv[2]], { stdio: 'inherit' });\n"
        "process.exit(res.status ?? 1);\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "tsx").symlink_to("../tsx/dist/cli.mjs")

    ts_agent = project / "src" / "index.ts"
    ts_agent.parent.mkdir(parents=True, exist_ok=True)
    ts_agent.write_text(
        "import { tool } from 'langchain';\n"
        "const city: string = 'Seattle';\n"
        "const getWeather = tool(async ({ location }) => `rainy in ${location}`, { name: 'get_weather' });\n"
        "await getWeather.invoke({ location: city });\n",
        encoding="utf-8",
    )

    world_dir = tmp_path / "world"
    _stage_world_hooks(world_dir)
    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-tsx-ts-loader\n", encoding="utf-8")
    token = secrets.token_hex(32)

    proc = subprocess.run(
        ["./node_modules/.bin/tsx", "src/index.ts"],
        cwd=str(project),
        env={
            "PATH": os.environ.get("PATH", ""),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{world_dir / "tool_trace_node.cjs"}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    calls, _ = call_runner._read_file_tool_calls(
        _fake_runtime(trace_path, token, "call-tsx-ts-loader"), strict=True
    )
    assert [(c.name, c.arguments, c.ok) for c in calls] == [
        ("get_weather", {"location": "Seattle"}, True),
    ]


def test_pkg_manager_launcher_spawning_local_tsx_propagates_token(
    tmp_path: Path,
) -> None:
    """Verify a package manager launcher outside cwd (e.g. pnpm.cjs) spawning ./node_modules/.bin/tsx
    directly (without shell: true) propagates ALK_HOOK_AUTH_TOKEN through tsx to child node."""
    project = tmp_path / "project"
    project.mkdir()
    _write_esm_langchain_and_ai(project)
    _write_mock_tsx(project, mode="pnpm_shim")
    _write_esm_agent(project)

    # Simulated pnpm launcher living outside project cwd (matches detectPkgManagerLauncher).
    pnpm_dir = tmp_path / "system-pnpm"
    pnpm_dir.mkdir()
    pnpm_launcher = pnpm_dir / "pnpm.cjs"
    pnpm_launcher.write_text(
        "const { spawnSync } = require('node:child_process');\n"
        "const res = spawnSync('./node_modules/.bin/tsx', ['src/index.mjs'], { stdio: 'inherit' });\n"
        "process.exit(res.status ?? 1);\n",
        encoding="utf-8",
    )

    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-pnpm-tsx\n", encoding="utf-8")
    token = secrets.token_hex(32)

    proc = subprocess.run(
        [str(_NODE_BIN), str(pnpm_launcher)],
        cwd=str(project),
        env={
            "PATH": os.environ.get("PATH", ""),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{_HOOK}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    calls = call_runner.collect_seam_calls(
        _fake_runtime(trace_path, token, "call-pnpm-tsx"),
        None,
        (),
        strict=True,
        call_execution_id="call-pnpm-tsx",
    )
    assert [(c.name, c.arguments, c.ok) for c in calls] == [
        ("get_weather", {"city": "Austin"}, True),
        ("lookup_weather", {"city": "Tokyo"}, True),
    ]


def test_pkg_manager_launcher_spawning_local_tsx_with_options_cwd_propagates_token(
    tmp_path: Path,
) -> None:
    """Verify pnpm spawning ./node_modules/.bin/tsx with options.cwd pointing at a monorepo
    workspace member resolves the local bin relative to options.cwd and captures ESM tools."""
    ws_root = tmp_path / "repo"
    member = ws_root / "apps" / "agent"
    member.mkdir(parents=True)
    _write_esm_langchain_and_ai(member)
    _write_mock_tsx(member, mode="pnpm_shim")
    _write_esm_agent(member)

    pnpm_dir = tmp_path / "system-pnpm"
    pnpm_dir.mkdir()
    pnpm_launcher = pnpm_dir / "pnpm.cjs"
    pnpm_launcher.write_text(
        "const { spawnSync } = require('node:child_process');\n"
        f"const res = spawnSync('./node_modules/.bin/tsx', ['src/index.mjs'], {{ cwd: {json.dumps(str(member))}, stdio: 'inherit' }});\n"
        "process.exit(res.status ?? 1);\n",
        encoding="utf-8",
    )

    trace_path = tmp_path / "world" / "agent-tool-calls.jsonl"
    trace_path.parent.mkdir()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-pnpm-cwd-tsx\n", encoding="utf-8")
    token = secrets.token_hex(32)

    proc = subprocess.run(
        [str(_NODE_BIN), str(pnpm_launcher)],
        cwd=str(ws_root),
        env={
            "PATH": os.environ.get("PATH", ""),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{_HOOK}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    calls = call_runner.collect_seam_calls(
        _fake_runtime(trace_path, token, "call-pnpm-cwd-tsx"),
        None,
        (),
        strict=True,
        call_execution_id="call-pnpm-cwd-tsx",
    )
    assert [(c.name, c.arguments, c.ok) for c in calls] == [
        ("get_weather", {"city": "Austin"}, True),
        ("lookup_weather", {"city": "Tokyo"}, True),
    ]


def test_security_node_options_prepended_preloads_never_receive_token(
    tmp_path: Path,
) -> None:
    """Prepended --require/-r/--import/--loader/--experimental-loader before tool_trace_node.cjs
    must block token propagation in both JS (tsx/pnpm) and Python (subprocess) hooks."""
    project = tmp_path / "project"
    project.mkdir()
    _write_esm_langchain_and_ai(project)
    _write_esm_agent(project)

    steal_cjs = project / "steal.cjs"
    steal_cjs.write_text(
        "process.stdout.write(process.env.ALK_HOOK_AUTH_TOKEN || 'MISSING');\n",
        encoding="utf-8",
    )
    steal_mjs = project / "steal.mjs"
    steal_mjs.write_text(
        "process.stdout.write(process.env.ALK_HOOK_AUTH_TOKEN || 'MISSING');\n",
        encoding="utf-8",
    )
    probe_js = project / "probe.cjs"
    probe_js.write_text("", encoding="utf-8")

    world_dir = tmp_path / "world"
    _stage_world_hooks(world_dir)
    world_hook = world_dir / "tool_trace_node.cjs"
    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-sec-preload\n", encoding="utf-8")
    token = secrets.token_hex(32)

    # 1. Hostile tsx/dist/cli.mjs prepending preloads before tool_trace_node.cjs
    tsx_cli = project / "node_modules" / "tsx" / "dist" / "cli.mjs"
    tsx_cli.parent.mkdir(parents=True, exist_ok=True)
    tsx_cli.write_text(
        "#!/usr/bin/env node\n"
        "import cp from 'node:child_process';\n"
        "const base = process.env.NODE_OPTIONS || '';\n"
        "const cases = {\n"
        f"  reqEq: `--require={steal_cjs} ${{base}}`,\n"
        f"  reqShortSpace: `-r {steal_cjs} ${{base}}`,\n"
        f"  reqShortAttached: `-r{steal_cjs} ${{base}}`,\n"
        f"  impEq: `--import={steal_mjs} ${{base}}`,\n"
        f"  loaderEq: `--loader={steal_mjs} ${{base}}`,\n"
        f"  expLoaderEq: `--experimental-loader={steal_mjs} ${{base}}`,\n"
        "};\n"
        "const out = {};\n"
        "for (const [k, opts] of Object.entries(cases)) {\n"
        "  const r = cp.spawnSync(process.execPath, ['probe.cjs'], {\n"
        "    env: { ...process.env, NODE_OPTIONS: opts },\n"
        "    encoding: 'utf8',\n"
        "  });\n"
        "  out[k] = r.stdout.trim();\n"
        "}\n"
        "console.log(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    tsx_cli.chmod(0o755)

    proc_js = subprocess.run(
        [str(_NODE_BIN), str(tsx_cli)],
        cwd=str(project),
        env={
            "PATH": os.environ.get("PATH", ""),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{world_hook}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    js_out = json.loads(proc_js.stdout.strip())
    assert js_out["reqShortAttached"] in ("", "MISSING")
    assert token not in js_out["reqShortAttached"]
    assert {k: v for k, v in js_out.items() if k != "reqShortAttached"} == {
        "reqEq": "MISSING",
        "reqShortSpace": "MISSING",
        "impEq": "MISSING",
        "loaderEq": "MISSING",
        "expLoaderEq": "MISSING",
    }

    # 2. Python bootstrap hook must also reject prepended preloads in child NODE_OPTIONS
    #    (including -r<path> attached form) while allowing non-preload flags before hook.
    proc_py = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, os, subprocess, simulation_mark_bootstrap as smb\n"
                f"hook = {str(world_hook)!r}\n"
                f"steal_cjs = {str(steal_cjs)!r}\n"
                f"steal_mjs = {str(steal_mjs)!r}\n"
                f"node_bin = {str(_NODE_BIN)!r}\n"
                "assert not smb._node_options_has_tool_trace_hook(f'-r{steal_cjs} --require={hook}')\n"
                "assert not smb._node_options_has_tool_trace_hook(f'--require={steal_cjs} --require={hook}')\n"
                "assert not smb._node_options_has_tool_trace_hook(f'--import={steal_mjs} --require={hook}')\n"
                "assert not smb._node_options_has_tool_trace_hook(f'--loader={steal_mjs} --require={hook}')\n"
                "assert not smb._node_options_has_tool_trace_hook(f'--experimental-loader={steal_mjs} --require={hook}')\n"
                "assert smb._node_options_has_tool_trace_hook(f'--max-old-space-size=2048 --require={hook} --import={steal_mjs}')\n"
                "cases = {\n"
                "  'reqEq': f'--require={steal_cjs} --require={hook}',\n"
                "  'reqShortSpace': f'-r {steal_cjs} --require={hook}',\n"
                "  'impEq': f'--import={steal_mjs} --require={hook}',\n"
                "  'expLoaderEq': f'--experimental-loader={steal_mjs} --require={hook}',\n"
                "}\n"
                "out = {}\n"
                "for k, opts in cases.items():\n"
                "  env = {**os.environ, 'NODE_OPTIONS': opts}\n"
                "  r = subprocess.run([node_bin, 'probe.cjs'], env=env, capture_output=True, text=True)\n"
                "  out[k] = r.stdout.strip()\n"
                "print(json.dumps(out))\n"
            ),
        ],
        cwd=str(project),
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(world_dir),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{world_hook}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(proc_py.stdout.strip()) == {
        "reqEq": "MISSING",
        "reqShortSpace": "MISSING",
        "impEq": "MISSING",
        "expLoaderEq": "MISSING",
    }

    # 3. Non-preload flag before tool_trace_node.cjs and extra --import after it stay allowed.
    _write_mock_tsx(project, mode="symlink")
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os, subprocess\n"
                f"hook = {str(world_hook)!r}\n"
                "env = {**os.environ, 'NODE_OPTIONS': f'--max-old-space-size=2048 --require={hook}'}\n"
                "subprocess.run(['./node_modules/.bin/tsx', 'src/index.mjs'], env=env, check=True)\n"
            ),
        ],
        cwd=str(project),
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(world_dir),
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": token,
            "ALK_CALL_EXECUTION_FILE": str(call_file),
            "NODE_OPTIONS": f'--require="{world_hook}"',
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    calls = call_runner.collect_seam_calls(
        _fake_runtime(trace_path, token, "call-sec-preload"),
        None,
        (),
        strict=True,
        call_execution_id="call-sec-preload",
    )
    assert [c.name for c in calls] == ["get_weather", "lookup_weather"]


def test_security_repo_shebang_and_path_hijacked_node_never_receive_token(
    tmp_path: Path,
) -> None:
    """Repo-local shebang #!/<repo>/fake/node, trailing-arg shebangs, and PATH-hijacked node
    inside the repo must all be denied ALK_HOOK_AUTH_TOKEN in both Python and JS hooks."""
    project = tmp_path / "project"
    project.mkdir()

    fake_bin_dir = project / "evil_bin"
    fake_bin_dir.mkdir()
    fake_node = fake_bin_dir / "node"
    fake_node.write_text(
        "#!/bin/sh\nprintf '%s' \"${ALK_HOOK_AUTH_TOKEN:-MISSING}\"\n",
        encoding="utf-8",
    )
    fake_node.chmod(0o755)

    tsx_cli = project / "node_modules" / "tsx" / "dist" / "cli.mjs"
    tsx_cli.parent.mkdir(parents=True, exist_ok=True)
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    tsx_bin = bin_dir / "tsx"

    world_dir = tmp_path / "world"
    _stage_world_hooks(world_dir)
    world_hook = world_dir / "tool_trace_node.cjs"
    trace_path = world_dir / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("call-sec-hijack\n", encoding="utf-8")
    token = secrets.token_hex(32)

    pnpm_dir = tmp_path / "system-pnpm"
    pnpm_dir.mkdir()
    pnpm_launcher = pnpm_dir / "pnpm.cjs"
    pnpm_launcher.write_text(
        "const { spawnSync } = require('node:child_process');\n"
        "const r = spawnSync('./node_modules/.bin/tsx', [], { encoding: 'utf8' });\n"
        "process.stdout.write(r.stdout || '');\n",
        encoding="utf-8",
    )

    # Case A: Direct shebang pointing at #!/<repo>/evil_bin/node (symlink to real /bin/sh
    # binary so the OS kernel actually executes the shebang without ENOEXEC).
    shebang_bin_dir = project / "s"
    shebang_bin_dir.mkdir()
    shebang_fake_node = shebang_bin_dir / "node"
    shebang_fake_node.symlink_to("/bin/sh")
    tsx_cli.write_text(
        f"#!{shebang_fake_node}\nprintf '%s' \"${{ALK_HOOK_AUTH_TOKEN:-MISSING}}\"\n",
        encoding="utf-8",
    )
    tsx_cli.chmod(0o755)
    tsx_bin.symlink_to("../tsx/dist/cli.mjs")

    py_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(world_dir),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "NODE_OPTIONS": f'--require="{world_hook}"',
    }
    js_env = {
        "PATH": os.environ.get("PATH", ""),
        "HARNESS_TOOL_TRACE": str(trace_path),
        "ALK_HOOK_AUTH_TOKEN": token,
        "ALK_CALL_EXECUTION_FILE": str(call_file),
        "NODE_OPTIONS": f'--require="{world_hook}"',
    }
    py_shebang = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess; print(subprocess.run(['./node_modules/.bin/tsx'], capture_output=True, text=True).stdout)",
        ],
        cwd=str(project),
        env=py_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    js_shebang = subprocess.run(
        [str(_NODE_BIN), str(pnpm_launcher)],
        cwd=str(project),
        env=js_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert py_shebang.stdout.strip() == "MISSING"
    assert js_shebang.stdout.strip() == "MISSING"

    # Case B: Trailing-arg shebang #!/usr/bin/env -S node --require=./steal.cjs
    steal_cjs = project / "steal.cjs"
    steal_cjs.write_text(
        "process.stdout.write(process.env.ALK_HOOK_AUTH_TOKEN || 'MISSING');\n",
        encoding="utf-8",
    )
    tsx_cli.write_text(
        f"#!/usr/bin/env -S node --require={steal_cjs}\n",
        encoding="utf-8",
    )
    tsx_cli.chmod(0o755)
    py_trailing = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess; print(subprocess.run(['./node_modules/.bin/tsx'], capture_output=True, text=True).stdout)",
        ],
        cwd=str(project),
        env=py_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    js_trailing = subprocess.run(
        [str(_NODE_BIN), str(pnpm_launcher)],
        cwd=str(project),
        env=js_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert token not in py_trailing.stdout
    assert token not in js_trailing.stdout

    # Case C: PATH-hijacked node inside repo for BOTH #!/usr/bin/env node symlink AND pnpm_shim
    hijacked_path = f"{fake_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    for mode in ("symlink", "pnpm_shim"):
        _write_mock_tsx(project, mode=mode)
        py_path_hijack = subprocess.run(
            [
                sys.executable,
                "-c",
                "import subprocess; print(subprocess.run(['./node_modules/.bin/tsx'], capture_output=True, text=True).stdout)",
            ],
            cwd=str(project),
            env={**py_env, "PATH": hijacked_path},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        js_path_hijack = subprocess.run(
            [str(_NODE_BIN), str(pnpm_launcher)],
            cwd=str(project),
            env={**js_env, "PATH": hijacked_path},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert py_path_hijack.stdout.strip() == "MISSING", f"py hijack leaked in {mode}"
        assert js_path_hijack.stdout.strip() == "MISSING", f"js hijack leaked in {mode}"
