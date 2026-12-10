"""Wave 0 unit tests for CUA contract, authoring, invocation adapters, timeouts, and detection.

Covers:
- G1a: Preserving surface-runtime env placeholders in bundle_author_v2
- G2a: Generalized callable (module:function, Class.method, signature introspection)
- G2b: MCP stdio invocation kind + mcp_stdio_adapter HTTP bridge
- G3: runtime_owns_tools for browser/desktop surfaces
- G4: Node packaging for pnpm, single workspace package subdir, and tsx commands
- G5: 600s turn timeouts for surface contracts (Voice/Chat defaults untouched)
- G9: Hoisted simulated-site build guidance for non-deferred entrypoints
- G11: browser-use-sdk / CUA packages + pyproject.toml / requirements*.txt / package.json scanning
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import agent_type_check, build as harness_build
from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    SURFACE_RUNTIME_ENV_PLACEHOLDERS,
    _NODE_WORKSPACE_BIN,
    _NPM_INSTALL,
    _PNPM_INSTALL,
    _YARN_BERRY_INSTALL,
    _plan_source_process,
    author_bundle_v2,
    resolve_environment_plan,
)
from fi.alk.harness.chat_call_runner import (
    DEFAULT_CHAT_TARGET_TIMEOUT_SECONDS,
    SURFACE_CHAT_TARGET_TIMEOUT_SECONDS,
    _chat_target_timeout_seconds,
)
from fi.alk.harness.contract import (
    AgentContract,
    Runtime,
    RuntimeInterface,
    SurfaceNeeds,
    SurfaceSite,
    generated_chat_interface_problem,
    runtime_owns_tools,
)
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    RepositorySource,
    SourceKind,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CALLBACK_ADAPTER = REPO_ROOT / "src/fi/alk/harness/callback_http_adapter.py"
MCP_ADAPTER = REPO_ROOT / "src/fi/alk/harness/mcp_stdio_adapter.py"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _job(connector: str = "auto") -> HarnessJob:
    return HarnessJob(
        job_id="wave0-job",
        run_id="wave0-run",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY, local_path="/tmp/repo"
        ),
        agent=AgentConnection(connector=connector),
    )


def _base_contract(**overrides: Any) -> AgentContract:
    payload: dict[str, Any] = {
        "agent": "cua_agent",
        "one_liner": "Operates a web portal.",
        "modality": "chat",
        "real_use_cases": ["Complete a task on the portal"],
        "hard_constraints": ["Never delete data"],
        "system_prompt_excerpt": "You operate the portal carefully.",
    }
    payload.update(overrides)
    return AgentContract.model_validate(payload)


def _wait_health(base: str, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except OSError:
            if proc.poll() is not None:
                err = (
                    proc.stderr.read().decode("utf-8", errors="replace")
                    if proc.stderr
                    else ""
                )
                pytest.fail(f"adapter exited early ({proc.returncode}): {err}")
            time.sleep(0.1)
    pytest.fail(f"adapter at {base} did not become healthy")


def _post_json(url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# G1a: Preserve surface-runtime env placeholders
# ---------------------------------------------------------------------------


def test_g1a_preserves_all_surface_runtime_env_placeholders_in_compose(
    tmp_path: Path,
) -> None:
    (tmp_path / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("\n", encoding="utf-8")
    env_lines = "\n".join(
        f"      - VAR_{name}=${{{name}}}"
        for name in sorted(SURFACE_RUNTIME_ENV_PLACEHOLDERS)
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    build: .\n"
        "    command: ['python', 'agent.py']\n"
        "    ports:\n"
        "      - '8080:8080'\n"
        "    environment:\n"
        f"{env_lines}\n"
        "      - EMBEDDED_DISP=--display=${DISPLAY}\n"
        "      - UNRELATED_EMPTY=${UNRELATED_NON_SURFACE_VAR}\n"
        "      - UNRELATED_DEFAULT=${UNRELATED_WITH_DEFAULT:-fallback}\n",
        encoding="utf-8",
    )
    plan = resolve_environment_plan(
        tmp_path,
        _job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python",
            "execution": "compose",
            "compose_file": "docker-compose.yml",
            "service": "agent",
            "interface": {
                "kind": "http",
                "protocol": "fi.alk",
                "port": 8080,
                "path": "/chat",
            },
        },
        environment_needs=["browser", "desktop"],
    )
    control = next(p for p in plan.processes if p.name == "agent")
    for name in SURFACE_RUNTIME_ENV_PLACEHOLDERS:
        assert control.environment[f"VAR_{name}"] == f"${{{name}}}", (
            f"expected placeholder ${{{name}}} to be preserved"
        )
    assert control.environment["EMBEDDED_DISP"] == "--display=${DISPLAY}"
    assert control.environment["UNRELATED_EMPTY"] == ""
    assert control.environment["UNRELATED_DEFAULT"] == "fallback"


def test_g1a_alk_yaml_allows_surface_placeholders_and_still_forbids_arbitrary_ones(
    tmp_path: Path,
) -> None:
    (tmp_path / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("\n", encoding="utf-8")
    (tmp_path / "alk.yaml").write_text(
        'schema_version: "1"\n'
        "runtime:\n"
        "  environment:\n"
        '    MY_CDP: "${ALK_BROWSER_CDP_URL}"\n'
        '    MY_DISPLAY: "${DISPLAY}"\n',
        encoding="utf-8",
    )
    plan = resolve_environment_plan(
        tmp_path,
        _job(),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "agent.py"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        },
        environment_needs=["browser", "desktop"],
    )
    control = next(p for p in plan.processes if p.name == "agent")
    assert control.environment["MY_CDP"] == "${ALK_BROWSER_CDP_URL}"
    assert control.environment["MY_DISPLAY"] == "${DISPLAY}"

    (tmp_path / "alk.yaml").write_text(
        'schema_version: "1"\n'
        "runtime:\n"
        "  environment:\n"
        '    BAD_VAR: "${ARBITRARY_SECRET}"\n',
        encoding="utf-8",
    )
    with pytest.raises(
        BundleAuthorError, match="runtime_environment_interpolation_forbidden"
    ):
        resolve_environment_plan(
            tmp_path,
            _job(),
            contract_modality="chat",
            contract_interface_kind="command",
            contract_runtime={
                "language": "python",
                "execution": "native",
                "command": ["python", "agent.py"],
                "interface": {"kind": "command", "protocol": "fi.alk"},
            },
        )


# ---------------------------------------------------------------------------
# G2a: Generalized callable (module:function, Class.method, signature introspection)
# ---------------------------------------------------------------------------


def test_g2a_contract_validates_callable_entrypoint() -> None:
    iface = RuntimeInterface(
        kind="callable",
        protocol="fi.alk",
        entrypoint="computer_use_demo.loop:sampling_loop",
    )
    assert iface.entrypoint == "computer_use_demo.loop:sampling_loop"
    assert generated_chat_interface_problem(Runtime(interface=iface)) is None

    cls_iface = RuntimeInterface(
        kind="callable",
        protocol="fi.alk",
        entrypoint="pkg.runner:WebAgent.run_task",
    )
    assert cls_iface.entrypoint == "pkg.runner:WebAgent.run_task"

    with pytest.raises(ValueError, match="runtime_callable_entrypoint_invalid"):
        RuntimeInterface(kind="callable", entrypoint="not-valid-no-colon")

    with pytest.raises(
        ValueError, match="runtime_callable_entrypoint_requires_callable"
    ):
        RuntimeInterface(
            kind="http",
            port=8080,
            path="/chat",
            entrypoint="mod:func",
        )


def test_g2a_bundle_author_uses_declared_callable_entrypoint_without_agent_callback(
    tmp_path: Path,
) -> None:
    pkg = tmp_path / "computer_use_demo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "loop.py").write_text(
        "async def sampling_loop(messages):\n"
        "    return [{'role': 'assistant', 'content': [{'type': 'text', 'text': 'done'}]}]\n",
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("\n", encoding="utf-8")

    plan = resolve_environment_plan(
        tmp_path,
        _job(),
        contract_modality="chat",
        contract_interface_kind="callable",
        contract_runtime={
            "language": "python",
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": "computer_use_demo.loop:sampling_loop",
            },
        },
        environment_needs=["desktop"],
    )
    control = next(p for p in plan.processes if p.name == "agent")
    assert (
        control.environment["ALK_CALLBACK_ENTRYPOINT"]
        == "computer_use_demo.loop:sampling_loop"
    )


@pytest.mark.parametrize(
    ("entrypoint", "expected_substring"),
    [
        ("sample_agent:sync_prompt", "prompt:book a flight"),
        ("sample_agent:async_task", "async_task:book a flight:t-42"),
        ("sample_agent:Runner.run_messages", "msgs:1:book a flight"),
        ("sample_agent:sampling_loop_like", "anthropic block reply"),
        ("sample_agent:kwargs_agent", "kwargs:book a flight"),
    ],
)
def test_g2a_callback_adapter_generalized_signatures_without_fi_simulate(
    tmp_path: Path, entrypoint: str, expected_substring: str
) -> None:
    (tmp_path / "sample_agent.py").write_text(
        "def sync_prompt(prompt: str) -> str:\n"
        "    return f'prompt:{prompt}'\n"
        "\n"
        "async def async_task(task: str, thread_id: str = '') -> dict:\n"
        "    return {'content': f'async_task:{task}:{thread_id}'}\n"
        "\n"
        "class Runner:\n"
        "    def run_messages(self, messages):\n"
        "        return {'output': f'msgs:{len(messages)}:{messages[-1][\"content\"]}'}\n"
        "\n"
        "async def sampling_loop_like(messages):\n"
        "    return [\n"
        "        *messages,\n"
        "        {'role': 'assistant', 'content': [{'type': 'text', 'text': 'anthropic block reply'}]},\n"
        "    ]\n"
        "\n"
        "def kwargs_agent(**kwargs):\n"
        "    return f\"kwargs:{kwargs['prompt']}\"\n",
        encoding="utf-8",
    )
    # Shadow `fi` so we also verify callback_http_adapter works in repos without fi.simulate!
    (tmp_path / "fi.py").write_text(
        "raise ImportError('no fi here')\n", encoding="utf-8"
    )
    script = tmp_path / "adapter.py"
    script.write_text(CALLBACK_ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        env={
            "PATH": os.environ.get("PATH", ""),
            "ALK_CALLBACK_ENTRYPOINT": entrypoint,
            "PORT": str(port),
            "PYTHONPATH": str(tmp_path),
        },
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_health(base, proc)
        status, body = _post_json(
            f"{base}/invoke",
            {
                "thread_id": "t-42",
                "messages": [{"role": "user", "content": "book a flight"}],
                "new_message": {"role": "user", "content": "book a flight"},
            },
        )
        assert status == 200, body
        assert expected_substring in body["content"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# G2b: MCP stdio invocation kind + mcp_stdio_adapter
# ---------------------------------------------------------------------------


def test_g2b_contract_validates_mcp_interface() -> None:
    iface = RuntimeInterface(
        kind="mcp", protocol="fi.alk", mcp_tool="browse_web", mcp_arg_name="task"
    )
    assert iface.kind == "mcp"
    assert iface.path == "/invoke"
    assert iface.mcp_tool == "browse_web"
    assert iface.mcp_arg_name == "task"
    assert generated_chat_interface_problem(Runtime(interface=iface)) is None

    alias = RuntimeInterface(kind="mcp-stdio")
    assert alias.kind == "mcp"
    assert alias.path == "/invoke"

    with pytest.raises(ValueError, match="runtime_mcp_options_require_mcp"):
        RuntimeInterface(kind="http", port=8080, path="/chat", mcp_tool="browse")


def test_g2b_mcp_stdio_adapter_roundtrip_explicit_and_autodiscover(
    tmp_path: Path,
) -> None:
    fake_server = tmp_path / "fake_mcp_server.py"
    fake_server.write_text(
        "import json, sys\n"
        "initialized = False\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    method = msg.get('method')\n"
        "    req_id = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': '1.0'}}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif method == 'notifications/initialized':\n"
        "        initialized = True\n"
        "    elif method == 'tools/list':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': 'run_browser_task', 'description': 'Run task', 'inputSchema': {'type': 'object', 'properties': {'instruction': {'type': 'string'}}, 'required': ['instruction']}}]}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif method == 'tools/call':\n"
        "        params = msg.get('params') or {}\n"
        "        name = params.get('name')\n"
        "        args = params.get('arguments') or {}\n"
        "        if args.get('instruction') == 'FAIL':\n"
        "            resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'boom'}]}}\n"
        "        else:\n"
        "            resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'content': [{'type': 'text', 'text': f'init={initialized} tool={name} arg={args}'}]}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    script = tmp_path / "mcp_adapter.py"
    script.write_text(MCP_ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        env={
            "PATH": os.environ.get("PATH", ""),
            "PORT": str(port),
            "ALK_MCP_COMMAND": json.dumps([sys.executable, str(fake_server)]),
            # Omit ALK_MCP_TOOL and ALK_MCP_ARG_NAME to test auto-discovery!
        },
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_health(base, proc)
        status, body = _post_json(
            f"{base}/invoke",
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "open checkout"}],
                "new_message": {"role": "user", "content": "open checkout"},
            },
        )
        assert status == 200, body
        assert "init=True" in body["content"]
        assert "tool=run_browser_task" in body["content"]
        assert "open checkout" in body["content"]

        # Verify isError propagates as 500
        err_status, err_body = _post_json(
            f"{base}/invoke",
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "FAIL"}],
                "new_message": {"role": "user", "content": "FAIL"},
            },
        )
        assert err_status == 500
        assert "boom" in err_body["error"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_g2b_bundle_author_wires_mcp_stdio_adapter(tmp_path: Path) -> None:
    (tmp_path / "mcp_server.py").write_text("print('mcp')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("\n", encoding="utf-8")
    plan = resolve_environment_plan(
        tmp_path,
        _job(),
        contract_modality="chat",
        contract_interface_kind="mcp",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "mcp_server.py"],
            "interface": {
                "kind": "mcp",
                "protocol": "fi.alk",
                "mcp_tool": "browse",
                "mcp_arg_name": "goal",
            },
        },
        environment_needs=["browser"],
    )
    control = next(p for p in plan.processes if p.name == "agent")
    assert json.loads(control.environment["ALK_MCP_COMMAND"])[-1] == "mcp_server.py"
    assert control.environment["ALK_MCP_TOOL"] == "browse"
    assert control.environment["ALK_MCP_ARG_NAME"] == "goal"
    assert control.environment["ALK_MCP_TIMEOUT_SECONDS"] == "600"
    assert control.environment["PORT"] == "{{PORT_agent}}"
    assert any(probe.path == "/health" for probe in plan.readiness)


# ---------------------------------------------------------------------------
# G3: runtime_owns_tools for browser/desktop surfaces
# ---------------------------------------------------------------------------


def test_g3_runtime_owns_tools_for_surfaces_and_preserves_voice_chat() -> None:
    browser_contract = _base_contract(
        modality="chat",
        environment_needs=["browser"],
        tools=[{"name": "click_element", "description": "Click DOM element"}],
        tool_entrypoints=[],
    )
    assert runtime_owns_tools(browser_contract) is True
    assert harness_build.blockers(browser_contract, "/tmp/repo") == []

    desktop_contract = _base_contract(
        modality="chat",
        environment_needs=["desktop"],
        tools=[{"name": "mouse_click", "description": "Click screen"}],
        tool_entrypoints=[],
    )
    assert runtime_owns_tools(desktop_contract) is True
    assert harness_build.blockers(desktop_contract, "/tmp/repo") == []

    # Plain chat agent with closure tools is STILL rejected (zero regression)
    plain_chat = _base_contract(
        modality="chat",
        environment_needs=[],
        tools=[{"name": "lookup_order", "description": "Look up order"}],
        tool_entrypoints=[],
    )
    assert runtime_owns_tools(plain_chat) is False
    assert len(harness_build.blockers(plain_chat, "/tmp/repo")) == 1

    # Voice agent keeps existing behavior
    voice_with_cmd = _base_contract(
        modality="voice",
        environment_needs=[],
        runtime=Runtime(command=["python", "agent.py"]),
    )
    voice_without_runtime = _base_contract(modality="voice", environment_needs=[])
    assert runtime_owns_tools(voice_with_cmd) is True
    assert runtime_owns_tools(voice_without_runtime) is False


# ---------------------------------------------------------------------------
# G4: Node packaging (pnpm, single workspace package subdir, tsx commands)
# ---------------------------------------------------------------------------


def _node_kwargs(root: Path, command: list[str]) -> dict[str, Any]:
    return {
        "language": "node",
        "name": "agent",
        "root": root,
        "entry": None,
        "control": True,
        "needs_secrets": False,
        "port": 8080,
        "environment": {},
        "depends_on": [],
        "run_override": command,
    }


def test_g4_pnpm_standalone_and_tsx_commands(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "stagehand-agent", "packageManager": "pnpm@9.15.4"}),
        encoding="utf-8",
    )
    (tmp_path / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n", encoding="utf-8"
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text(
        "console.log('ready')\n", encoding="utf-8"
    )

    for cmd, expected in (
        (["npx", "tsx", "src/index.ts"], ["./node_modules/.bin/tsx", "src/index.ts"]),
        (["pnpm", "exec", "tsx", "src/index.ts"], ["./node_modules/.bin/tsx", "src/index.ts"]),
        (["node", "--import", "tsx", "src/index.ts"], ["node", "--import", "tsx", "src/index.ts"]),
    ):
        proc = _plan_source_process(tmp_path, **_node_kwargs(tmp_path, cmd))
        assert proc.build_commands[-1] == _PNPM_INSTALL
        assert proc.run_command == expected


def test_g4_pnpm_workspace_package_subdir_and_packaging(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps({"name": "mono", "private": True, "packageManager": "pnpm@9.15.4"}),
        encoding="utf-8",
    )
    (source / "pnpm-workspace.yaml").write_text(
        "packages:\n  - 'packages/*'\n", encoding="utf-8"
    )
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    pkg = source / "packages" / "stagehand-agent"
    (pkg / "src").mkdir(parents=True)
    (pkg / "package.json").write_text(
        json.dumps({"name": "stagehand-agent", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (pkg / "src" / "server.ts").write_text("console.log('ok')\n", encoding="utf-8")

    proc = _plan_source_process(
        source, **_node_kwargs(pkg, ["pnpm", "exec", "tsx", "src/server.ts"])
    )
    assert proc.working_directory == "."
    assert proc.source_component == "packages/stagehand-agent"
    assert proc.build_commands[-1] == _PNPM_INSTALL
    assert proc.run_command == [*_NODE_WORKSPACE_BIN, "../..", "tsx", "src/server.ts"]

    # Listed Yarn workspace members are supported; unlisted folders remain refused.
    yarn_repo = tmp_path / "yarn_repo"
    yarn_pkg = yarn_repo / "packages" / "agent"
    yarn_pkg.mkdir(parents=True)
    (yarn_repo / "package.json").write_text(
        json.dumps(
            {
                "name": "y",
                "private": True,
                "packageManager": "yarn@4.5.0",
                "workspaces": ["packages/*"],
            }
        ),
        encoding="utf-8",
    )
    (yarn_repo / "yarn.lock").write_text("__metadata:\n  version: 8\n", encoding="utf-8")
    (yarn_pkg / "package.json").write_text(json.dumps({"name": "agent"}), encoding="utf-8")
    (yarn_pkg / "server.js").write_text("console.log(1)\n", encoding="utf-8")
    yarn_proc = _plan_source_process(
        yarn_repo, **_node_kwargs(yarn_pkg, ["node", "server.js"])
    )
    assert yarn_proc.working_directory == "."
    assert yarn_proc.source_component == "packages/agent"
    assert yarn_proc.build_commands[-1] == _YARN_BERRY_INSTALL
    assert yarn_proc.run_command == ["node", "server.js"]

    unlisted_pkg = yarn_repo / "other" / "agent"
    unlisted_pkg.mkdir(parents=True)
    (unlisted_pkg / "package.json").write_text(
        json.dumps({"name": "other-agent"}), encoding="utf-8"
    )
    (unlisted_pkg / "server.js").write_text("console.log(1)\n", encoding="utf-8")
    with pytest.raises(BundleAuthorError, match="runtime_node_layout_unsupported"):
        _plan_source_process(
            yarn_repo, **_node_kwargs(unlisted_pkg, ["node", "server.js"])
        )


def test_g4_bundle_author_packages_pnpm_workspace_with_tsx(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps({"name": "mono", "private": True}),
        encoding="utf-8",
    )
    (source / "pnpm-workspace.yaml").write_text(
        "packages:\n  - 'apps/*'\n", encoding="utf-8"
    )
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    app = source / "apps" / "cua"
    (app / "src").mkdir(parents=True)
    (app / "package.json").write_text(json.dumps({"name": "cua"}), encoding="utf-8")
    (app / "src" / "index.ts").write_text("console.log('ok')\n", encoding="utf-8")

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = _base_contract(
        environment_needs=["browser"],
        runtime=Runtime(
            language="node",
            workdir="apps/cua",
            command=["npx", "tsx", "src/index.ts"],
            interface=RuntimeInterface(
                kind="http", protocol="fi.alk", port=8080, path="/chat"
            ),
        ),
    )
    (authoring / "contract.json").write_text(
        contract.model_dump_json(), encoding="utf-8"
    )
    (authoring / "world.json").write_text(
        json.dumps(
            {"schema": [], "seed": {}, "simulator_prompt": "Test", "sub_goals": []}
        ),
        encoding="utf-8",
    )
    scen_dir = authoring / "scenarios" / "s1"
    scen_dir.mkdir(parents=True)
    (scen_dir / "scenario.json").write_text(
        json.dumps(
            {
                "name": "s1",
                "scenario_key": "s1",
                "description": "test",
                "user_persona": "user",
                "instruction": "do task",
                "checks": [],
            }
        ),
        encoding="utf-8",
    )
    bundle = author_bundle_v2(
        source=source,
        job=_job().model_copy(update={"scenario_count": 1}),
        authoring=authoring,
        output=tmp_path / "bundle",
    )
    agent = next(
        p for p in bundle.processes if p.name == bundle.runtime.control_service
    )
    assert _PNPM_INSTALL in agent.build_commands
    assert (tmp_path / "bundle" / agent.working_directory / "pnpm-lock.yaml").is_file()
    assert (
        tmp_path / "bundle" / agent.working_directory / "apps/cua/src/index.ts"
    ).is_file()


# ---------------------------------------------------------------------------
# G5: CUA Turn Timeouts = 600s (Voice/Chat untouched)
# ---------------------------------------------------------------------------


def test_g5_surface_turn_timeouts_default_to_600_and_chat_voice_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", raising=False)
    assert DEFAULT_CHAT_TARGET_TIMEOUT_SECONDS == 300.0
    assert SURFACE_CHAT_TARGET_TIMEOUT_SECONDS == 600.0
    assert _chat_target_timeout_seconds(has_surface=False) == 300.0
    assert _chat_target_timeout_seconds(has_surface=True) == 600.0

    # Explicit env override still respected
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "420")
    assert _chat_target_timeout_seconds(has_surface=True) == 420.0
    monkeypatch.delenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", raising=False)

    # Subprocess adapter timeout set to 600 ONLY when environment_needs is non-empty
    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("\n", encoding="utf-8")
    runtime = {
        "language": "python",
        "execution": "native",
        "command": ["python", "agent.py"],
        "interface": {"kind": "command", "protocol": "fi.alk"},
    }
    plain_plan = resolve_environment_plan(
        tmp_path,
        _job(),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime=runtime,
        environment_needs=[],
    )
    plain_control = next(p for p in plain_plan.processes if p.name == "agent")
    assert "ALK_SUBPROCESS_TIMEOUT_SECONDS" not in plain_control.environment

    surface_plan = resolve_environment_plan(
        tmp_path,
        _job(),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime=runtime,
        environment_needs=["browser"],
    )
    surface_control = next(p for p in surface_plan.processes if p.name == "agent")
    assert surface_control.environment["ALK_SUBPROCESS_TIMEOUT_SECONDS"] == "540"


# ---------------------------------------------------------------------------
# G9: Hoist simulated-site build guidance
# ---------------------------------------------------------------------------


def test_g9_simulated_site_guidance_included_when_not_deferred_and_absent_for_chat(
    tmp_path: Path,
) -> None:
    site_contract = _base_contract(
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="Acme Portal",
                    purpose="Orders",
                    host="portal.acme.test",
                    mode="simulated",
                    key_flows=["approve_order"],
                )
            ]
        ),
    )
    # Non-deferred (e.g. `alk harness build` / `alk harness auto`)
    stage_local, _ = harness_build.open_stage(
        site_contract, out=tmp_path / "local", deferred_runtime=False
    )
    assert "write_site_handler" in stage_local.spec.system_prompt
    assert "scaffold_site" in stage_local.spec.system_prompt
    assert "save_site" in stage_local.spec.system_prompt

    # Deferred (e.g. `alk harness author`) still has it once (not duplicated)
    stage_deferred, _ = harness_build.open_stage(
        site_contract, out=tmp_path / "deferred", deferred_runtime=True
    )
    assert stage_deferred.spec.system_prompt.count("scaffold_site") >= 1
    assert stage_deferred.spec.system_prompt.count("contract.surface.sites") == 1

    # Plain Voice/Chat does NOT get the hoisted simulated-site guidance paragraph
    chat_contract = _base_contract(modality="chat", environment_needs=[])
    stage_chat, _ = harness_build.open_stage(
        chat_contract, out=tmp_path / "chat", deferred_runtime=False
    )
    assert (
        "This browser agent targets a simulated site declared in contract.surface.sites."
        not in stage_chat.spec.system_prompt
    )
    assert (
        "This browser agent targets a simulated site declared in contract.surface.sites."
        in stage_local.spec.system_prompt
    )


# ---------------------------------------------------------------------------
# G11: browser-use-sdk + dependency manifest scanning
# ---------------------------------------------------------------------------


def test_g11_detects_browser_and_cua_packages_in_manifests_and_imports(
    tmp_path: Path,
) -> None:
    # pyproject.toml with browser-use-sdk
    r1 = tmp_path / "r1"
    r1.mkdir()
    (r1 / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["browser-use-sdk>=0.1.0", "openai"]\n',
        encoding="utf-8",
    )
    (r1 / "agent.py").write_text("import openai\n", encoding="utf-8")
    assert "browser-use-sdk" in agent_type_check.browser_tools_found(r1)
    assert agent_type_check.tool_kind("browser-use-sdk") == agent_type_check.BROWSER

    # requirements-agent.txt with cua-agent, gui-agents, playwright-mcp
    r2 = tmp_path / "r2"
    r2.mkdir()
    (r2 / "requirements-agent.txt").write_text(
        "# agent deps\ncua-agent==0.4.0\ngui_agents>=0.2\nplaywright-mcp\n",
        encoding="utf-8",
    )
    (r2 / "agent.py").write_text("x = 1\n", encoding="utf-8")
    found_r2 = agent_type_check.browser_tools_found(r2)
    assert {"cua-agent", "gui-agents", "playwright-mcp"} <= set(found_r2)
    assert agent_type_check.tool_kind("cua-agent") == agent_type_check.COMPUTER_USE
    assert agent_type_check.tool_kind("computer-agent") == agent_type_check.COMPUTER_USE
    assert agent_type_check.tool_kind("gui-agents") == agent_type_check.COMPUTER_USE
    assert agent_type_check.tool_kind("playwright-mcp") == agent_type_check.BROWSER

    # package.json with @browserbasehq/stagehand and browser-use-sdk
    r3 = tmp_path / "r3"
    r3.mkdir()
    (r3 / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {
                    "@browserbasehq/stagehand": "^1.0.0",
                    "browser-use-sdk": "^0.1.0",
                }
            }
        ),
        encoding="utf-8",
    )
    found_r3 = agent_type_check.browser_tools_found(r3)
    assert "@browserbasehq/stagehand" in found_r3
    assert "browser-use-sdk" in found_r3

    # Clean chat repo with no browser/CUA deps still returns empty
    r4 = tmp_path / "r4"
    r4.mkdir()
    (r4 / "pyproject.toml").write_text(
        '[project]\nname = "chat"\ndependencies = ["openai>=1.0", "fastapi"]\n',
        encoding="utf-8",
    )
    (r4 / "requirements.txt").write_text("httpx\npydantic\n", encoding="utf-8")
    (r4 / "agent.py").write_text("import openai\n", encoding="utf-8")
    assert agent_type_check.browser_tools_found(r4) == []


def test_g2b_and_g5_mcp_client_content_length_framing_and_runner_accepts_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(["echo", "ok"]))
    from fi.alk.harness import (
        chat_call_runner,
        mcp_stdio_adapter,
        subprocess_http_adapter,
    )
    from fi.alk.harness.call_runner import CallRunnerContext
    from fi.alk.harness.chat_call_runner import HostedChatCallRunner

    # Subprocess timeout defaults to 110s and honors ALK_SUBPROCESS_TIMEOUT_SECONDS=600
    monkeypatch.delenv("ALK_SUBPROCESS_TIMEOUT_SECONDS", raising=False)
    assert subprocess_http_adapter._subprocess_timeout_seconds() == 110.0
    monkeypatch.setenv("ALK_SUBPROCESS_TIMEOUT_SECONDS", "600")
    assert subprocess_http_adapter._subprocess_timeout_seconds() == 600.0
    monkeypatch.delenv("ALK_SUBPROCESS_TIMEOUT_SECONDS", raising=False)

    # MCPStdioClient with Content-Length framing, explicit tool_name, arg_name, static_args, clean close
    lsp_server = tmp_path / "lsp_mcp_server.py"
    lsp_server.write_text(
        "import json, sys\n"
        "def send(obj):\n"
        "    body = json.dumps(obj).encode('utf-8')\n"
        "    sys.stdout.buffer.write(f'Content-Length: {len(body)}\\r\\n\\r\\n'.encode('ascii') + body)\n"
        "    sys.stdout.buffer.flush()\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    rid = msg.get('id')\n"
        "    if m == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {}}})\n"
        "    elif m == 'tools/list':\n"
        "        send({'jsonrpc': '2.0', 'id': rid, 'result': {'tools': [{'name': 'act'}, {'name': 'other'}]}})\n"
        "    elif m == 'tools/call':\n"
        "        args = msg['params']['arguments']\n"
        "        send({'jsonrpc': '2.0', 'id': rid, 'result': {'content': [{'type': 'text', 'text': f\"{args['mode']}:{args['goal']}\"}]}})\n",
        encoding="utf-8",
    )
    client = mcp_stdio_adapter.MCPStdioClient(
        [sys.executable, str(lsp_server)],
        tool_name="act",
        arg_name="goal",
        static_args={"mode": "fast"},
        timeout_seconds=15.0,
    )
    try:
        out = client.invoke({"new_message": {"role": "user", "content": "check cart"}})
        assert out == {"content": "fast:check cart", "mcp_tool": "act"}
    finally:
        client.close()
    assert client._proc is None

    # HostedChatCallRunner accepts kind='mcp' (progresses past interface check to target_http check)
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    mcp_contract = _base_contract(
        environment_needs=["browser"],
        runtime=Runtime(
            language="python",
            command=["python", "mcp_server.py"],
            interface=RuntimeInterface(kind="mcp", protocol="fi.alk", mcp_tool="act"),
        ),
    )
    (bundle_dir / "contract.json").write_text(
        mcp_contract.model_dump_json(), encoding="utf-8"
    )
    ctx = CallRunnerContext(
        job=_job(),
        bundle_dir=bundle_dir,
        work_directory=tmp_path,
        evidence_seam="world_db",
        target_provider_secret_values={},
        simulator_provider_secret_values={},
        attempt_number=1,
        source_directory=tmp_path,
    )
    runner = HostedChatCallRunner(SimpleNamespace(), ctx)
    dummy_runtime = SimpleNamespace(endpoints={})
    dummy_scenario = SimpleNamespace(scenario_key="s1", scenario_id="s1")
    with pytest.raises(
        chat_call_runner.CallAborted, match="chat_capability_unavailable"
    ):
        asyncio.run(runner.run(dummy_scenario, dummy_runtime))


def test_g4_npm_workspace_package_subdir(tmp_path: Path) -> None:
    source = tmp_path / "mono"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps(
            {
                "name": "mono",
                "private": True,
                "packageManager": "npm@10.9.2",
                "workspaces": ["apps/*"],
            }
        ),
        encoding="utf-8",
    )
    (source / "package-lock.json").write_text("{}", encoding="utf-8")
    app = source / "apps" / "cua-agent"
    app.mkdir(parents=True)
    (app / "package.json").write_text(
        json.dumps({"name": "cua-agent"}), encoding="utf-8"
    )
    (app / "index.ts").write_text("console.log('ready')\n", encoding="utf-8")

    proc = _plan_source_process(
        source, **_node_kwargs(app, ["node", "--import", "tsx", "index.ts"])
    )
    assert proc.working_directory == "."
    assert proc.source_component == "apps/cua-agent"
    assert proc.build_commands[-1] == _NPM_INSTALL
    assert proc.run_command[-4:] == ["node", "--import", "tsx", "index.ts"]


def test_auto_enable_local_certified_surfaces_browser_desktop_and_host_aliases(
    tmp_path, monkeypatch
):
    """Local --certified runs auto-enable browser/desktop surface metadata + non-.test aliases
    once understand writes contract.json so real repos never hit browser/desktop refusal."""
    import json
    import shutil
    from fi.alk.harness.browser_environment import environment_failure
    from fi.alk.harness.cli import _auto_enable_local_certified_surfaces
    from fi.alk.harness.contract import AgentContract, SurfaceNeeds, SurfaceSite
    from fi.alk.harness.job import (
        AgentConnection,
        ExecutionMode,
        HarnessJob,
        RepositorySource,
        SourceKind,
    )

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/Xvfb" if name == "Xvfb" else None)

    # 1. Browser repo with hard-coded real host (e.g. Moodle-Agent)
    browser_dir = tmp_path / "moodle"
    browser_dir.mkdir()
    browser_contract = AgentContract(
        agent="moodle-agent",
        one_liner="Moodle assistant",
        modality="chat",
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="plaksha_moodle",
                    host="dle.plaksha.edu.in",
                    mode="simulated",
                    purpose="Moodle portal",
                )
            ]
        ),
    )
    (browser_dir / "contract.json").write_text(browser_contract.model_dump_json(), encoding="utf-8")
    browser_job = HarnessJob(
        job_id="moodle-1",
        run_id="moodle-1",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(kind=SourceKind.LOCAL_REPOSITORY, local_path=str(browser_dir)),
        agent=AgentConnection(connector="auto"),
        metadata={"generic_harness_v1": True},
    )
    _auto_enable_local_certified_surfaces(browser_dir, browser_job)
    assert browser_job.metadata["browser_local_world"] is True
    assert "desktop_environment" not in browser_job.metadata
    assert browser_job.metadata["site_host_aliases"] == {"dle.plaksha.edu.in": "dle-plaksha.test"}
    assert environment_failure(browser_contract, browser_job.metadata) is None
    persisted = json.loads((browser_dir / "job.json").read_text(encoding="utf-8"))
    assert persisted["metadata"]["browser_local_world"] is True

    # 2. Desktop repo (e.g. computer-use-demo)
    desk_dir = tmp_path / "cud"
    desk_dir.mkdir()
    desk_contract = AgentContract(
        agent="computer-use-demo",
        one_liner="Desktop CUA",
        modality="chat",
        environment_needs=["desktop"],
    )
    (desk_dir / "contract.json").write_text(desk_contract.model_dump_json(), encoding="utf-8")
    desk_job = HarnessJob(
        job_id="cud-1",
        run_id="cud-1",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(kind=SourceKind.LOCAL_REPOSITORY, local_path=str(desk_dir)),
        agent=AgentConnection(connector="auto"),
        metadata={"generic_harness_v1": True},
    )
    _auto_enable_local_certified_surfaces(desk_dir, desk_job)
    assert isinstance(desk_job.metadata["desktop_environment"], dict)
    assert desk_job.metadata["desktop_environment"]["enabled"] is True
    assert environment_failure(desk_contract, desk_job.metadata) is None


def test_local_host_runtime_limits_satisfies_cua_admission():
    """alk harness auto --certified populates host cpu_units & memory_mb so CUA admission never
    clamps a multi-core host down to Pydantic's 1 vCPU / 512 MiB defaults."""
    from fi.alk.harness.cli import _local_host_runtime_limits
    from fi.alk.harness.process_runtime import admit_parallelism

    cpus, mem_mb = _local_host_runtime_limits()
    assert cpus >= 2
    assert mem_mb >= 4096
    admitted = admit_parallelism(
        2,
        cpu_observed=float(cpus),
        mem_observed_gib=mem_mb / 1024.0,
        cpu_declared=float(cpus),
        mem_declared_gib=mem_mb / 1024.0,
        environment_needs=("browser",),
    )
    assert admitted >= 1


def test_python_repo_with_companion_package_json_not_refused_as_non_python(tmp_path):
    """Python repos with companion package.json (e.g. Moodle-Agent using @playwright/mcp)
    and main.py at root must not fail with runtime_language_unsupported."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "package.json").write_text('{"dependencies":{"@playwright/mcp":"1.0.0"}}\n', encoding="utf-8")
    proc = _plan_source_process(
        tmp_path,
        language="python",
        name="agent",
        root=tmp_path,
        entry="main.py",
        control=True,
        needs_secrets=False,
    )
    assert proc.name == "agent"
