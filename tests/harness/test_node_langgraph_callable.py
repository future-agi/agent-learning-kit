"""Regression tests for native Node LangGraph.js CLI validation and Node-only callable refusal."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import authoring_runtime_validation
from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    author_bundle_v2,
    resolve_environment_plan,
)
from fi.alk.harness.contract import AgentContract, DataStore, Runtime, RuntimeInterface
from fi.alk.harness.failure_reasons import reason_of
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)
from fi.alk.harness.runtime_repair import (
    RuntimePlanPatch,
    RuntimeRepairMode,
    _contract_hash,
    validate_runtime_plan_patch,
)
from fi.alk.harness.tools import accept_contract


def _job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-v2",
            "run_id": "run-v2",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _write_langgraphjs_repo(
    root: Path,
    *,
    with_cli_in_pkg: bool = False,
    with_cli_in_lock: bool = False,
    with_compose: bool = False,
    with_server_js: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "graph.ts").write_text(
        "export const graph = { invoke: async () => ({}) };\n",
        encoding="utf-8",
    )
    (root / "langgraph.json").write_text(
        json.dumps(
            {
                "node_version": "20",
                "graphs": {"memory_agent": "./src/graph.ts:graph"},
            }
        ),
        encoding="utf-8",
    )
    dev_deps: dict[str, str] = {"typescript": "^5.5.0"}
    if with_cli_in_pkg:
        dev_deps["@langchain/langgraph-cli"] = "^0.1.20"
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "js-graph-agent",
                "packageManager": "yarn@1.22.22",
                "dependencies": {"@langchain/langgraph": "^0.2.0"},
                "devDependencies": dev_deps,
            }
        ),
        encoding="utf-8",
    )
    lock_text = (
        '# yarn lockfile v1\n\n@langchain/langgraph@^0.2.0:\n  version "0.2.1"\n'
    )
    if with_cli_in_lock:
        lock_text += '\n"@langchain/langgraph-cli@^0.1.20":\n  version "0.1.20"\n'
    (root / "yarn.lock").write_text(lock_text, encoding="utf-8")
    if with_compose:
        (root / "compose.yml").write_text(
            "services:\n  agent:\n    build: .\n    command: [npx, '@langchain/langgraph-cli', dev]\n",
            encoding="utf-8",
        )
    if with_server_js:
        (root / "server.js").write_text(
            "const http = require('http');\nhttp.createServer((q, r) => r.end('{}')).listen(3000);\n",
            encoding="utf-8",
        )
    return root


def _base_contract_payload(runtime: dict) -> dict:
    return {
        "agent": "js-graph-agent",
        "modality": "chat",
        "one_liner": "A chat assistant.",
        "real_use_cases": ["Answer a user question"],
        "data_store": {"kind": "none"},
        "runtime": runtime,
    }


def _result_text(result: dict) -> str:
    return "\n".join(
        str(block.get("text") or "")
        for block in (result.get("content") or [])
        if isinstance(block, dict)
    )


def _is_accepted(result: dict) -> bool:
    return not result.get("is_error") and "Accepted and saved" in _result_text(result)


def test_accept_contract_rejects_uninstalled_langgraphjs_cli_and_npx_package_specs(
    tmp_path: Path,
) -> None:
    repo = _write_langgraphjs_repo(tmp_path / "repo")
    out = tmp_path / "out"
    out.mkdir()

    for bad_runtime in (
        {
            "language": "node",
            "execution": "native",
            "command": ["npx", "@langchain/langgraph-cli", "dev"],
            "required_environment": {"agent": []},
        },
        {
            "language": "node",
            "execution": "native",
            "command": ["npx", "@langchain/langgraph-cli", "dev"],
            "interface": {
                "kind": "http",
                "protocol": "json_template",
                "port": 2024,
                "path": "/runs/wait",
                "request_template": {"input": "{{new_message_content}}"},
                "response_path": "messages.-1.content",
            },
            "required_environment": {"agent": []},
        },
        {
            "language": "node",
            "execution": "native",
            "command": ["pnpm", "dlx", "@langchain/langgraph-cli", "dev"],
            "required_environment": {"agent": []},
        },
        {
            "language": "node",
            "execution": "native",
            "command": ["./node_modules/.bin/langgraphjs", "dev"],
            "required_environment": {"agent": []},
        },
        {
            "language": "node",
            "execution": "native",
            "command": ["langgraphjs", "dev"],
            "required_environment": {"agent": []},
        },
    ):
        result = accept_contract(
            _base_contract_payload(bad_runtime),
            out,
            source_root=repo,
            require_setup_contract=True,
        )
        assert not _is_accepted(result), f"expected refusal for {bad_runtime['command']}"
        text = _result_text(result)
        assert "runtime_node_command_required" in text
        if "missing-chat-interface" in text:
            assert text.index("runtime_node_command_required") < text.index(
                "missing-chat-interface"
            )
        assert not (out / "contract.json").exists()


def test_accept_contract_steers_npx_when_cli_installed_and_preserves_local_langgraphjs(
    tmp_path: Path,
) -> None:
    repo = _write_langgraphjs_repo(tmp_path / "repo", with_cli_in_pkg=True)
    out = tmp_path / "out"
    out.mkdir()

    # npx @langchain/langgraph-cli dev is still rejected on native Node, steering to local bin.
    steered = accept_contract(
        _base_contract_payload(
            {
                "language": "node",
                "execution": "native",
                "command": ["npx", "@langchain/langgraph-cli", "dev"],
                "required_environment": {"agent": []},
            }
        ),
        out,
        source_root=repo,
        require_setup_contract=True,
    )
    assert not _is_accepted(steered)
    steered_text = _result_text(steered)
    assert "runtime_node_command_required" in steered_text
    assert "node_modules/.bin/langgraphjs" in steered_text

    # Installed local binaries MUST continue to pass with build-written LangGraph interface.
    for good_cmd in (
        ["node", "node_modules/.bin/langgraphjs", "dev", "--no-browser"],
        ["./node_modules/.bin/langgraphjs", "dev"],
        ["langgraphjs", "dev"],
        ["npx", "langgraphjs", "dev"],
    ):
        dest = tmp_path / f"ok-{good_cmd[0].replace('/', '_')}-{len(good_cmd)}"
        dest.mkdir()
        accepted = accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "command": good_cmd,
                    "required_environment": {"agent": []},
                }
            ),
            dest,
            source_root=repo,
            require_setup_contract=True,
        )
        assert _is_accepted(accepted), f"expected acceptance for {good_cmd}: {accepted}"

    # Transitive lockfile-only install also stays allowed.
    lock_repo = _write_langgraphjs_repo(tmp_path / "lock-repo", with_cli_in_lock=True)
    lock_dest = tmp_path / "lock-ok"
    lock_dest.mkdir()
    accepted_lock = accept_contract(
        _base_contract_payload(
            {
                "language": "node",
                "execution": "native",
                "command": ["node", "node_modules/.bin/langgraphjs", "dev"],
                "required_environment": {"agent": []},
            }
        ),
        lock_dest,
        source_root=lock_repo,
        require_setup_contract=True,
    )
    assert _is_accepted(accepted_lock), accepted_lock

    # Compose execution keeps npx @langchain/langgraph-cli dev allowed.
    compose_repo = _write_langgraphjs_repo(tmp_path / "compose-repo", with_compose=True)
    compose_dest = tmp_path / "compose-ok"
    compose_dest.mkdir()
    accepted_compose = accept_contract(
        _base_contract_payload(
            {
                "language": "node",
                "execution": "compose",
                "compose_file": "compose.yml",
                "service": "agent",
                "command": ["npx", "@langchain/langgraph-cli", "dev"],
                "required_environment": {"agent": []},
            }
        ),
        compose_dest,
        source_root=compose_repo,
        require_setup_contract=True,
    )
    assert _is_accepted(accepted_compose), accepted_compose


def test_accept_contract_rejects_node_and_langgraphjs_callable_but_keeps_python_langgraph(
    tmp_path: Path,
) -> None:
    repo = _write_langgraphjs_repo(tmp_path / "js-repo")
    out = tmp_path / "out"
    out.mkdir()

    for bad_runtime in (
        {
            "language": "node",
            "execution": "auto",
            "command": [],
            "interface": {"kind": "callable", "protocol": "fi.alk"},
            "required_environment": {"agent": []},
        },
        {
            "language": "",
            "execution": "auto",
            "command": [],
            "interface": {"kind": "callable", "protocol": "fi.alk"},
            "required_environment": {"agent": []},
        },
    ):
        result = accept_contract(
            _base_contract_payload(bad_runtime),
            out,
            source_root=repo,
            require_setup_contract=True,
        )
        assert not _is_accepted(result)
        assert "runtime_node_http_interface_required" in _result_text(result)

    # Python single-graph langgraph.json callable MUST remain accepted.
    py_repo = tmp_path / "py-repo"
    py_repo.mkdir()
    (py_repo / "agent.py").write_text("graph = object()\n", encoding="utf-8")
    (py_repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"support": "./agent.py:graph"}}), encoding="utf-8"
    )
    (py_repo / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
    py_out = tmp_path / "py-out"
    py_out.mkdir()
    py_res = accept_contract(
        _base_contract_payload(
            {
                "execution": "auto",
                "command": [],
                "interface": {"kind": "callable", "protocol": "fi.alk"},
                "required_environment": {"agent": []},
            }
        ),
        py_out,
        source_root=py_repo,
        require_setup_contract=True,
    )
    assert _is_accepted(py_res), py_res


def test_runtime_repair_rejects_node_callable_and_uninstalled_langgraphjs_in_both_modes(
    tmp_path: Path,
) -> None:
    repo = _write_langgraphjs_repo(tmp_path / "repo", with_server_js=True)
    base_runtime = Runtime(
        language="node",
        execution="native",
        command=["npx", "@langchain/langgraph-cli", "dev"],
        interface=RuntimeInterface(
            kind="http",
            protocol="json_template",
            port=2024,
            path="/runs/wait",
            health_path="/ok",
            request_template={
                "assistant_id": "memory_agent",
                "input": {
                    "messages": [{"role": "user", "content": "{{new_message_content}}"}]
                },
            },
            response_path="messages.-1.content",
        ),
    )
    contract = AgentContract(
        agent="js-graph-agent",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=base_runtime,
    )
    base_hash = _contract_hash(contract)

    # 1. RUNTIME_PLAN mode: patching Node-only langgraph.json repo to callable is rejected.
    for lang in ("node", ""):
        patch_callable = RuntimePlanPatch(
            mode=RuntimeRepairMode.RUNTIME_PLAN,
            base_contract_hash=base_hash,
            diagnostic_codes=("generated_runtime_plan_invalid",),
            runtime=Runtime(
                language=lang,
                execution="auto",
                command=[],
                interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
            ),
            evidence_paths=("langgraph.json",),
            summary="Attempt Node callable fallback",
        )
        with pytest.raises(ValueError, match="runtime_node_http_interface_required"):
            validate_runtime_plan_patch(
                repo,
                contract,
                patch_callable,
                allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
            )

    # 2. CHAT_INGRESS mode: patching Node-only repo to callable is also rejected.
    ingress_callable = RuntimePlanPatch(
        mode=RuntimeRepairMode.CHAT_INGRESS,
        base_contract_hash=base_hash,
        diagnostic_codes=("chat_ingress_failed",),
        runtime=Runtime(
            language="node",
            execution="auto",
            command=[],
            interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
        ),
        evidence_paths=("langgraph.json",),
        summary="Attempt ingress Node callable fallback",
    )
    with pytest.raises(ValueError, match="runtime_node_http_interface_required"):
        validate_runtime_plan_patch(
            repo,
            contract,
            ingress_callable,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            allow_ingress_repair=True,
        )

    # 3. RUNTIME_PLAN mode: patching to uninstalled langgraphjs dev is rejected.
    patch_uninstalled = RuntimePlanPatch(
        mode=RuntimeRepairMode.RUNTIME_PLAN,
        base_contract_hash=base_hash,
        diagnostic_codes=("generated_runtime_plan_invalid",),
        runtime=base_runtime.model_copy(
            update={"command": ["./node_modules/.bin/langgraphjs", "dev"]}
        ),
        evidence_paths=("package.json",),
        summary="Try uninstalled local langgraphjs",
    )
    with pytest.raises(ValueError, match="runtime_node_command_required"):
        validate_runtime_plan_patch(
            repo,
            contract,
            patch_uninstalled,
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
        )

    # 4. RUNTIME_PLAN mode: patching to a real HTTP server command succeeds.
    patch_http = RuntimePlanPatch(
        mode=RuntimeRepairMode.RUNTIME_PLAN,
        base_contract_hash=base_hash,
        diagnostic_codes=("generated_runtime_plan_invalid",),
        runtime=base_runtime.model_copy(update={"command": ["node", "server.js"]}),
        evidence_paths=("server.js",),
        summary="Use node server.js",
    )
    repaired = validate_runtime_plan_patch(
        repo,
        contract,
        patch_http,
        allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
    )
    assert repaired.runtime is not None
    assert repaired.runtime.command == ["node", "server.js"]


def test_bundle_author_node_callable_raises_node_http_required_not_callback_missing(
    tmp_path: Path,
) -> None:
    repo = _write_langgraphjs_repo(tmp_path / "repo")

    # Native Node + callable without entrypoint MUST raise runtime_node_http_interface_required
    # (never Python callback_entrypoint_missing).
    with pytest.raises(
        BundleAuthorError, match="runtime_node_http_interface_required"
    ):
        resolve_environment_plan(
            repo,
            _job(),
            contract_modality="chat",
            contract_interface_kind="callable",
            contract_runtime={
                "language": "node",
                "execution": "auto",
                "command": [],
                "interface": {"kind": "callable", "protocol": "fi.alk"},
            },
        )

    # Full author_bundle_v2 with Node + callable + command MUST raise
    # runtime_node_http_interface_required (never generated_runtime_entrypoint_ambiguous).
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "agent": "js-graph-agent",
                "modality": "chat",
                "data_store": {"kind": "none"},
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": ["node", "server.js"],
                    "interface": {"kind": "callable", "protocol": "fi.alk"},
                },
            }
        ),
        encoding="utf-8",
    )
    from fi.alk.harness.framework_servers import NODE_CALLABLE_REFUSAL

    with pytest.raises(BundleAuthorError) as exc_info:
        author_bundle_v2(
            source=repo,
            job=_job(),
            authoring=authoring,
            output=tmp_path / "bundle-out",
            include_scenarios=False,
        )
    assert exc_info.value.args == (NODE_CALLABLE_REFUSAL,)


def test_bun_unlocked_npm_and_monorepo_nested_bins_preserve_dev_behavior(
    tmp_path: Path,
) -> None:
    # R1: Bun with bun.lock containing transitive @langchain/langgraph-cli stays accepted.
    bun_lock_repo = tmp_path / "bun-lock"
    (bun_lock_repo / "src").mkdir(parents=True)
    (bun_lock_repo / "src" / "graph.ts").write_text(
        "export const graph = {};\n", encoding="utf-8"
    )
    (bun_lock_repo / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"agent": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (bun_lock_repo / "package.json").write_text(
        json.dumps(
            {
                "name": "bun-agent",
                "packageManager": "bun@1.3.14",
                "dependencies": {"@myorg/agent-kit": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (bun_lock_repo / "bun.lock").write_text(
        '{"lockfileVersion": 1, "packages": {"@langchain/langgraph-cli": ["@langchain/langgraph-cli@0.1.20"]}}',
        encoding="utf-8",
    )
    o1 = tmp_path / "o1"
    o1.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "bun",
                    "version": "1.3.14",
                    "execution": "native",
                    "command": ["bun", "node_modules/.bin/langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            o1,
            source_root=bun_lock_repo,
            require_setup_contract=True,
        )
    )

    # R2: Bun running `bun x langgraphjs dev` stays accepted.
    o2 = tmp_path / "o2"
    o2.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "bun",
                    "version": "1.3.14",
                    "execution": "native",
                    "command": ["bun", "x", "langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            o2,
            source_root=bun_lock_repo,
            require_setup_contract=True,
        )
    )

    # R3: Unlocked npm repo (no lockfile) with transitive dependency stays accepted for local bin.
    unlocked_repo = tmp_path / "unlocked-npm"
    (unlocked_repo / "src").mkdir(parents=True)
    (unlocked_repo / "src" / "graph.ts").write_text(
        "export const graph = {};\n", encoding="utf-8"
    )
    (unlocked_repo / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"agent": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (unlocked_repo / "package.json").write_text(
        json.dumps(
            {
                "name": "npm-agent",
                "packageManager": "npm@10.8.2",
                "dependencies": {"@myorg/langgraph-meta": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    o3 = tmp_path / "o3"
    o3.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "command": ["./node_modules/.bin/langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            o3,
            source_root=unlocked_repo,
            require_setup_contract=True,
        )
    )

    # X1: Unlocked npm workspaces monorepo (no root dependencies, no lockfile) stays accepted.
    unlocked_ws = tmp_path / "unlocked-ws"
    (unlocked_ws / "src").mkdir(parents=True)
    (unlocked_ws / "src" / "graph.ts").write_text(
        "export const graph = {};\n", encoding="utf-8"
    )
    (unlocked_ws / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"agent": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (unlocked_ws / "package.json").write_text(
        json.dumps(
            {
                "name": "ws-root",
                "private": True,
                "packageManager": "npm@10.8.2",
                "workspaces": ["packages/*"],
            }
        ),
        encoding="utf-8",
    )
    ws_pkg = unlocked_ws / "packages" / "agent"
    ws_pkg.mkdir(parents=True)
    (ws_pkg / "package.json").write_text(
        json.dumps(
            {
                "name": "ws-agent",
                "devDependencies": {"@langchain/langgraph-cli": "^0.1.20"},
            }
        ),
        encoding="utf-8",
    )
    o3_ws = tmp_path / "o3-ws"
    o3_ws.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "command": ["./node_modules/.bin/langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            o3_ws,
            source_root=unlocked_ws,
            require_setup_contract=True,
        )
    )

    # R4: Monorepo nested binary launched from root stays accepted (with or without on-disk bin).
    mono = tmp_path / "mono"
    mono.mkdir()
    (mono / "package.json").write_text(
        json.dumps({"name": "mono", "private": True, "packageManager": "npm@10.8.2"}),
        encoding="utf-8",
    )
    (mono / "package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "packages": {}}), encoding="utf-8"
    )
    sub = mono / "apps" / "agent"
    (sub / "src").mkdir(parents=True)
    (sub / "src" / "graph.ts").write_text(
        "export const graph = {};\n", encoding="utf-8"
    )
    (sub / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"agent": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (sub / "package.json").write_text(
        json.dumps(
            {
                "name": "sub-agent",
                "devDependencies": {"@langchain/langgraph-cli": "^0.1.20"},
            }
        ),
        encoding="utf-8",
    )
    (sub / "node_modules" / ".bin").mkdir(parents=True)
    (sub / "node_modules" / ".bin" / "langgraphjs").write_text(
        "#!/usr/bin/env node\n", encoding="utf-8"
    )
    o4 = tmp_path / "o4"
    o4.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "workdir": ".",
                    "command": [
                        "node",
                        "apps/agent/node_modules/.bin/langgraphjs",
                        "dev",
                        "--config",
                        "apps/agent/langgraph.json",
                    ],
                    "required_environment": {"agent": []},
                }
            ),
            o4,
            source_root=mono,
            require_setup_contract=True,
        )
    )


def test_mixed_python_node_repos_and_dev_recovery_paths_stay_unchanged(
    tmp_path: Path,
) -> None:
    # R5 & R6: Polyglot repo with both JS langgraph.json and Python callable agent:run_agent.
    poly = _write_langgraphjs_repo(tmp_path / "poly", with_server_js=True)
    (poly / "agent.py").write_text(
        "import os\ndef run_agent(message: str) -> str:\n    return os.environ['OPENAI_API_KEY']\n",
        encoding="utf-8",
    )
    (poly / "requirements.txt").write_text("openai\n", encoding="utf-8")

    # R5: RUNTIME_PLAN repair adding required_environment on an accepted Python callable stays allowed.
    poly_callable = AgentContract(
        agent="poly-agent",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=Runtime(
            language="python",
            execution="auto",
            command=[],
            interface=RuntimeInterface(
                kind="callable", protocol="fi.alk", entrypoint="agent:run_agent"
            ),
        ),
    )
    repaired_env = validate_runtime_plan_patch(
        poly,
        poly_callable,
        RuntimePlanPatch(
            mode=RuntimeRepairMode.RUNTIME_PLAN,
            base_contract_hash=_contract_hash(poly_callable),
            diagnostic_codes=("generated_runtime_plan_invalid",),
            runtime=poly_callable.runtime.model_copy(
                update={"required_environment": {"agent": ["OPENAI_API_KEY"]}}
            ),
            evidence_paths=("agent.py",),
            summary="Add OPENAI_API_KEY",
        ),
        allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )
    assert repaired_env.runtime is not None
    assert repaired_env.runtime.required_environment == {"agent": ["OPENAI_API_KEY"]}

    # R6: CHAT_INGRESS repair switching Python command to verified Python callable stays allowed.
    poly_cmd = AgentContract(
        agent="poly-agent",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "agent.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    repaired_ingress = validate_runtime_plan_patch(
        poly,
        poly_cmd,
        RuntimePlanPatch(
            mode=RuntimeRepairMode.CHAT_INGRESS,
            base_contract_hash=_contract_hash(poly_cmd),
            diagnostic_codes=("chat_ingress_failed",),
            runtime=Runtime(
                language="python",
                execution="auto",
                command=[],
                interface=RuntimeInterface(
                    kind="callable", protocol="fi.alk", entrypoint="agent:run_agent"
                ),
            ),
            evidence_paths=("agent.py",),
            summary="Switch to Python callable",
        ),
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=True,
    )
    assert repaired_ingress.runtime is not None
    assert repaired_ingress.runtime.interface is not None
    assert repaired_ingress.runtime.interface.entrypoint == "agent:run_agent"

    # R7: Full-stack repo repairing a misread Node frontend contract to Python callable stays allowed.
    fullstack = tmp_path / "fullstack"
    fullstack.mkdir()
    (fullstack / "package.json").write_text(
        json.dumps({"name": "ui", "packageManager": "npm@10.8.2"}), encoding="utf-8"
    )
    (fullstack / "server.js").write_text("console.log('ui');\n", encoding="utf-8")
    (fullstack / "agent.py").write_text(
        "def run_agent(message: str) -> str:\n    return message\n", encoding="utf-8"
    )
    (fullstack / "requirements.txt").write_text("openai\n", encoding="utf-8")
    misread_node = AgentContract(
        agent="fullstack-agent",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=Runtime(
            language="node",
            execution="native",
            command=["node", "server.js"],
            interface=RuntimeInterface(
                kind="http",
                protocol="json_template",
                port=3000,
                path="/chat",
                request_template={"message": "{{new_message_content}}"},
                response_path="reply",
            ),
        ),
    )
    repaired_py = validate_runtime_plan_patch(
        fullstack,
        misread_node,
        RuntimePlanPatch(
            mode=RuntimeRepairMode.RUNTIME_PLAN,
            base_contract_hash=_contract_hash(misread_node),
            diagnostic_codes=("generated_runtime_plan_invalid",),
            runtime=Runtime(
                language="python",
                execution="auto",
                command=[],
                interface=RuntimeInterface(
                    kind="callable", protocol="fi.alk", entrypoint="agent:run_agent"
                ),
            ),
            evidence_paths=("agent.py",),
            summary="Switch misread Node frontend to Python callable",
        ),
        allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
    )
    assert repaired_py.runtime is not None
    assert repaired_py.runtime.interface is not None
    assert repaired_py.runtime.interface.entrypoint == "agent:run_agent"

    # R8: Node HTTP server with wrong initial interface (websocket) retains dev's repair recovery path.
    with pytest.raises(
        BundleAuthorError, match="runtime_node_http_interface_required"
    ) as exc_info:
        resolve_environment_plan(
            poly,
            _job(),
            contract_modality="chat",
            contract_interface_kind="websocket",
            contract_runtime={
                "language": "node",
                "execution": "native",
                "command": ["node", "server.js"],
                "interface": {"kind": "websocket", "protocol": "fi.alk"},
            },
        )
    val_err = authoring_runtime_validation.RuntimeValidationError(
        "runtime",
        f"BundleAuthorError: {exc_info.value}",
        reason=reason_of(exc_info.value),
    )
    diag = authoring_runtime_validation._fallback_diagnostic(val_err)
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="sha256:test",
            phase=RepairPhase.RUNTIME,
            diagnostics=(diag,),
        ),
        error=val_err,
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT
    auth = tmp_path / "auth"
    auth.mkdir()
    (auth / "contract.json").write_text("{}", encoding="utf-8")
    assert (
        authoring_runtime_validation.early_readiness_refusal(
            val_err,
            job=SimpleNamespace(metadata={}),
            source=poly,
            authoring=auth,
        )
        is None
    )


def test_mixed_python_langgraph_node_repo_runtime_plan_patch_keeps_dev_behavior(
    tmp_path: Path,
) -> None:
    """Mixed Python langgraph.json + Node package.json/server.js RUNTIME_PLAN patch with
    language='', Node command, and callable interface (no entrypoint) stays accepted as on dev
    because _callable_graph_without_callback drops the command and serves the Python graph."""
    mixed = tmp_path / "mixed-py-lg-node"
    mixed.mkdir()
    (mixed / "agent.py").write_text("graph = object()\n", encoding="utf-8")
    (mixed / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
    (mixed / "langgraph.json").write_text(
        json.dumps({"graphs": {"support": "./agent.py:graph"}}),
        encoding="utf-8",
    )
    (mixed / "package.json").write_text(
        json.dumps(
            {
                "name": "mixed-app",
                "packageManager": "npm@10.8.2",
                "scripts": {"start": "node server.js"},
                "dependencies": {"express": "^4.18.0"},
            }
        ),
        encoding="utf-8",
    )
    (mixed / "server.js").write_text(
        "const http = require('http');\nhttp.createServer((q, r) => r.end('ok')).listen(3000);\n",
        encoding="utf-8",
    )
    base = AgentContract(
        agent="mixed-app",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=Runtime(
            language="",
            execution="auto",
            command=["node", "server.js"],
            interface=RuntimeInterface(
                kind="http",
                protocol="json_template",
                port=3000,
                path="/chat",
                request_template={"message": "{{new_message_content}}"},
                response_path="reply",
            ),
        ),
    )
    base_hash = _contract_hash(base)

    for cmd in (["node", "server.js"], ["npm", "start"]):
        repaired = validate_runtime_plan_patch(
            mixed,
            base,
            RuntimePlanPatch(
                mode=RuntimeRepairMode.RUNTIME_PLAN,
                base_contract_hash=base_hash,
                diagnostic_codes=("generated_runtime_plan_invalid",),
                runtime=Runtime(
                    language="",
                    execution="auto",
                    command=cmd,
                    interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
                ),
                evidence_paths=("langgraph.json",),
                summary=f"Keep Python LangGraph callable despite {cmd}",
            ),
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
        )
        assert repaired.runtime is not None
        assert repaired.runtime.interface is not None
        assert repaired.runtime.interface.kind == "callable"
        assert repaired.runtime.command == cmd

    # Explicit language='node' on the same mixed repo is still refused as Node-only callable.
    with pytest.raises(ValueError, match="runtime_node_http_interface_required"):
        validate_runtime_plan_patch(
            mixed,
            base,
            RuntimePlanPatch(
                mode=RuntimeRepairMode.RUNTIME_PLAN,
                base_contract_hash=base_hash,
                diagnostic_codes=("generated_runtime_plan_invalid",),
                runtime=Runtime(
                    language="node",
                    execution="auto",
                    command=["node", "server.js"],
                    interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
                ),
                evidence_paths=("langgraph.json",),
                summary="Explicit Node language cannot use callable",
            ),
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
        )


def test_shared_langgraph_command_matcher_and_package_spec_predicate() -> None:
    from fi.alk.harness.framework_servers import (
        _is_langgraph_server_command,
        _is_langgraphjs_package_spec,
        _is_langgraphjs_server_command,
    )

    assert _is_langgraphjs_package_spec("@langchain/langgraph-cli")
    assert _is_langgraphjs_package_spec("@langchain/langgraph-cli@0.1.20")
    assert _is_langgraphjs_package_spec("@langchain/langgraph-cli@latest")
    assert not _is_langgraphjs_package_spec("@langchain/langgraph-cli-extra")
    assert not _is_langgraphjs_package_spec("langgraph-cli")

    assert _is_langgraph_server_command(["langgraph", "dev"])
    assert not _is_langgraphjs_server_command(["langgraph", "dev"])

    for js_cmd in (
        ["langgraphjs", "dev"],
        ["./node_modules/.bin/langgraphjs", "dev"],
        ["npx", "@langchain/langgraph-cli", "dev"],
        ["npx", "@langchain/langgraph-cli@0.1.20", "dev"],
        ["pnpm", "exec", "langgraphjs", "dev"],
    ):
        assert _is_langgraph_server_command(js_cmd)
        assert _is_langgraphjs_server_command(js_cmd)

    for non_dev in (
        ["npx", "@langchain/langgraph-cli-extra", "dev"],
        ["langgraphjs", "up"],
        ["npx", "@langchain/langgraph-cli", "build"],
    ):
        assert not _is_langgraph_server_command(non_dev)
        assert not _is_langgraphjs_server_command(non_dev)


def test_lockfile_package_key_matching_rejects_suffix_and_comment_false_positives(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.framework_servers import (
        _LANGGRAPHJS_PACKAGE,
        _lockfile_contains_package,
    )

    # 1. package-lock.json (v3, v1, alias, suffix false positive, unrelated URL)
    assert (
        _lockfile_contains_package(
            "package-lock.json",
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": "app"},
                        "node_modules/@langchain/langgraph-cli-extra": {
                            "version": "1.0.0",
                            "resolved": "https://registry.npmjs.org/@langchain/langgraph-cli-extra",
                        },
                        "node_modules/other": {
                            "version": "1.0.0",
                            "resolved": "https://example.com/@langchain/langgraph-cli/fake.tgz",
                        },
                    },
                }
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is False
    )
    assert (
        _lockfile_contains_package(
            "package-lock.json",
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": "app"},
                        "node_modules/@langchain/langgraph-cli": {"version": "0.1.20"},
                    },
                }
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is True
    )
    assert (
        _lockfile_contains_package(
            "package-lock.json",
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": "app"},
                        "node_modules/lgcli": {
                            "name": "@langchain/langgraph-cli",
                            "version": "0.1.20",
                        },
                    },
                }
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is True
    )
    assert (
        _lockfile_contains_package(
            "package-lock.json",
            json.dumps(
                {
                    "lockfileVersion": 1,
                    "dependencies": {
                        "@langchain/langgraph-cli-extra": {"version": "1.0.0"}
                    },
                }
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is False
    )
    assert (
        _lockfile_contains_package(
            "package-lock.json",
            json.dumps(
                {
                    "lockfileVersion": 1,
                    "dependencies": {
                        "outer": {
                            "version": "1.0.0",
                            "dependencies": {
                                "@langchain/langgraph-cli": {"version": "0.1.20"}
                            },
                        }
                    },
                }
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is True
    )

    # 2. pnpm-lock.yaml (v9, v6, v5, v5 registry-host, comment/suffix/peer false positives)
    from fi.alk.harness.framework_servers import _pnpm_package_name_from_key

    assert (
        _pnpm_package_name_from_key(
            "registry.example.org/@langchain/langgraph-cli/0.1.2"
        )
        == _LANGGRAPHJS_PACKAGE
    )
    assert (
        _pnpm_package_name_from_key(
            "registry.npmjs.org/@langchain/langgraph-cli/0.1.2"
        )
        == _LANGGRAPHJS_PACKAGE
    )
    assert (
        _pnpm_package_name_from_key(
            "registry.example.org:4873/@langchain/langgraph-cli/0.1.2_react@18.0.0"
        )
        == _LANGGRAPHJS_PACKAGE
    )
    assert _pnpm_package_name_from_key("registry.example.org/foo/1.0.0") == "foo"
    assert _pnpm_package_name_from_key("localhost:4873/foo/1.0.0") == "foo"
    assert (
        _pnpm_package_name_from_key(
            "registry.example.org/@langchain/langgraph-cli-extra/0.1.2"
        )
        == "@langchain/langgraph-cli-extra"
    )
    assert (
        _pnpm_package_name_from_key(
            "registry.example.org/other/1.0.0_@langchain/langgraph-cli@0.1.2"
        )
        == "other"
    )
    assert (
        _pnpm_package_name_from_key("/@langchain/langgraph-cli/0.1.2")
        == _LANGGRAPHJS_PACKAGE
    )
    assert (
        _pnpm_package_name_from_key("@langchain/langgraph-cli/0.1.2")
        == _LANGGRAPHJS_PACKAGE
    )

    assert (
        _lockfile_contains_package(
            "pnpm-lock.yaml",
            (
                "# @langchain/langgraph-cli comment\n"
                "lockfileVersion: '9.0'\n"
                "importers:\n"
                "  .: {}\n"
                "packages:\n"
                "  '@langchain/langgraph-cli-extra@1.0.0':\n"
                "    resolution: {integrity: sha512-abc}\n"
                "  'other@1.0.0(@langchain/langgraph-cli@0.1.20)':\n"
                "    resolution: {integrity: sha512-def}\n"
                "  registry.example.org/@langchain/langgraph-cli-extra/0.1.2:\n"
                "    resolution: {integrity: sha512-ghi}\n"
                "  registry.example.org/other/1.0.0_@langchain/langgraph-cli@0.1.2:\n"
                "    resolution: {integrity: sha512-jkl}\n"
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is False
    )
    for pnpm_real in (
        "lockfileVersion: '9.0'\npackages:\n  '@langchain/langgraph-cli@0.1.20':\n    resolution: {integrity: x}\n",
        "lockfileVersion: '6.0'\npackages:\n  /@langchain/langgraph-cli@0.1.20(react@18.0.0):\n    resolution: {integrity: x}\n",
        "lockfileVersion: 5.4\npackages:\n  /@langchain/langgraph-cli/0.1.20:\n    resolution: {integrity: x}\n",
        "lockfileVersion: 5.4\npackages:\n  registry.example.org/@langchain/langgraph-cli/0.1.2:\n    resolution: {integrity: x}\n",
        "lockfileVersion: 5.4\npackages:\n  registry.npmjs.org/@langchain/langgraph-cli/0.1.2:\n    resolution: {integrity: x}\n",
    ):
        assert (
            _lockfile_contains_package("pnpm-lock.yaml", pnpm_real, _LANGGRAPHJS_PACKAGE)
            is True
        )

    # End-to-end: pnpm v5 registry-host lockfile containing @langchain/langgraph-cli stays accepted,
    # while a suffix-only registry-host entry is refused.
    for suffix_only in (False, True):
        key_pkg = (
            f"{_LANGGRAPHJS_PACKAGE}-extra" if suffix_only else _LANGGRAPHJS_PACKAGE
        )
        p5_repo = tmp_path / f"pnpm-v5-host-{suffix_only}"
        (p5_repo / "src").mkdir(parents=True)
        (p5_repo / "src" / "graph.ts").write_text(
            "export const graph = {};\n", encoding="utf-8"
        )
        (p5_repo / "langgraph.json").write_text(
            json.dumps({"node_version": "20", "graphs": {"a": "./src/graph.ts:graph"}}),
            encoding="utf-8",
        )
        (p5_repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "a",
                    "packageManager": "pnpm@9.1.0",
                    "dependencies": {"@org/kit": "^1.0.0"},
                }
            ),
            encoding="utf-8",
        )
        (p5_repo / "pnpm-lock.yaml").write_text(
            f"lockfileVersion: 5.4\npackages:\n  registry.example.org/{key_pkg}/0.1.2:\n    resolution: {{integrity: x}}\n",
            encoding="utf-8",
        )
        p5_out = tmp_path / f"out-pnpm-v5-host-{suffix_only}"
        p5_out.mkdir()
        p5_res = accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "command": ["./node_modules/.bin/langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            p5_out,
            source_root=p5_repo,
            require_setup_contract=True,
        )
        if suffix_only:
            assert not _is_accepted(p5_res)
            assert "runtime_node_command_required" in _result_text(p5_res)
        else:
            assert _is_accepted(p5_res), p5_res

    # 3. yarn.lock (v1, v2+ Berry, alias, comment/URL/suffix false positives)
    assert (
        _lockfile_contains_package(
            "yarn.lock",
            (
                "# yarn lockfile v1\n"
                "# mentions @langchain/langgraph-cli in comment\n\n"
                '"@langchain/langgraph-cli-extra@^1.0.0":\n'
                '  version "1.0.0"\n'
                '  resolved "https://registry.yarnpkg.com/@langchain/langgraph-cli/-/fake.tgz"\n'
            ),
            _LANGGRAPHJS_PACKAGE,
        )
        is False
    )
    for yarn_real in (
        '# yarn lockfile v1\n\n"@langchain/langgraph-cli@^0.1.20":\n  version "0.1.20"\n',
        '__metadata:\n  version: 8\n\n"@langchain/langgraph-cli@npm:^0.1.20":\n  version: 0.1.20\n  resolution: "@langchain/langgraph-cli@npm:0.1.20"\n',
        '# yarn lockfile v1\n\n"lgcli@npm:@langchain/langgraph-cli@^0.1.20":\n  version "0.1.20"\n',
    ):
        assert (
            _lockfile_contains_package("yarn.lock", yarn_real, _LANGGRAPHJS_PACKAGE)
            is True
        )

    # End-to-end: suffix package in package-lock.json / pnpm-lock.yaml / yarn.lock is refused.
    for lock_name, lock_body, manager in (
        (
            "package-lock.json",
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": "a"},
                        "node_modules/@langchain/langgraph-cli-extra": {
                            "version": "1.0.0"
                        },
                    },
                }
            ),
            "npm@10.8.2",
        ),
        (
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\nimporters:\n  .: {}\npackages:\n  '@langchain/langgraph-cli-extra@1.0.0':\n    resolution: {integrity: x}\n",
            "pnpm@9.1.0",
        ),
        (
            "yarn.lock",
            '# yarn lockfile v1\n\n"@langchain/langgraph-cli-extra@^1.0.0":\n  version "1.0.0"\n',
            "yarn@1.22.22",
        ),
    ):
        repo = tmp_path / f"suffix-{lock_name}"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "graph.ts").write_text("export const graph = {};\n", encoding="utf-8")
        (repo / "langgraph.json").write_text(
            json.dumps({"node_version": "20", "graphs": {"a": "./src/graph.ts:graph"}}),
            encoding="utf-8",
        )
        (repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "a",
                    "packageManager": manager,
                    "dependencies": {"@langchain/langgraph": "^0.2.0"},
                }
            ),
            encoding="utf-8",
        )
        (repo / lock_name).write_text(lock_body, encoding="utf-8")
        out = tmp_path / f"out-{lock_name}"
        out.mkdir()
        res = accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "command": ["./node_modules/.bin/langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            out,
            source_root=repo,
            require_setup_contract=True,
        )
        assert not _is_accepted(res), f"expected refusal for suffix-only {lock_name}"
        assert "runtime_node_command_required" in _result_text(res)


def test_owner_resolution_matches_compile_workspace_root_and_nested_locks(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.framework_servers import _has_langgraphjs_cli_installed

    # 1. npm monorepo with CLI hoisted to root package.json / package-lock.json stays accepted.
    npm_mono = tmp_path / "npm-mono"
    npm_member = npm_mono / "apps" / "agent"
    (npm_member / "src").mkdir(parents=True)
    (npm_member / "src" / "graph.ts").write_text("export const graph = {};\n", encoding="utf-8")
    (npm_member / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"a": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (npm_mono / "package.json").write_text(
        json.dumps(
            {
                "name": "npm-mono",
                "private": True,
                "packageManager": "npm@10.8.2",
                "workspaces": ["apps/*"],
                "devDependencies": {"@langchain/langgraph-cli": "^0.1.20"},
            }
        ),
        encoding="utf-8",
    )
    (npm_mono / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "npm-mono"},
                    "node_modules/@langchain/langgraph-cli": {"version": "0.1.20"},
                },
            }
        ),
        encoding="utf-8",
    )
    (npm_member / "package.json").write_text(
        json.dumps(
            {
                "name": "agent",
                "dependencies": {"@langchain/langgraph": "^0.2.0"},
            }
        ),
        encoding="utf-8",
    )
    out_npm = tmp_path / "out-npm-mono"
    out_npm.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "workdir": "apps/agent",
                    "command": ["./node_modules/.bin/langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            out_npm,
            source_root=npm_mono,
            require_setup_contract=True,
        )
    )

    # 2. pnpm monorepo with CLI hoisted only to root pnpm-lock.yaml stays accepted.
    pnpm_mono = tmp_path / "pnpm-mono"
    pnpm_member = pnpm_mono / "apps" / "agent"
    (pnpm_member / "src").mkdir(parents=True)
    (pnpm_member / "src" / "graph.ts").write_text("export const graph = {};\n", encoding="utf-8")
    (pnpm_member / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"a": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (pnpm_mono / "package.json").write_text(
        json.dumps({"name": "pnpm-mono", "private": True, "packageManager": "pnpm@9.1.0"}),
        encoding="utf-8",
    )
    (pnpm_mono / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n", encoding="utf-8")
    (pnpm_mono / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\nimporters:\n  .:\n    devDependencies:\n      '@langchain/langgraph-cli': {specifier: ^0.1.20, version: 0.1.20}\npackages:\n  '@langchain/langgraph-cli@0.1.20':\n    resolution: {integrity: x}\n",
        encoding="utf-8",
    )
    (pnpm_member / "package.json").write_text(
        json.dumps(
            {
                "name": "agent",
                "dependencies": {"@langchain/langgraph": "^0.2.0"},
            }
        ),
        encoding="utf-8",
    )
    out_pnpm = tmp_path / "out-pnpm-mono"
    out_pnpm.mkdir()
    assert _is_accepted(
        accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "workdir": "apps/agent",
                    "command": ["pnpm", "exec", "langgraphjs", "dev"],
                    "required_environment": {"agent": []},
                }
            ),
            out_pnpm,
            source_root=pnpm_mono,
            require_setup_contract=True,
        )
    )

    # 3. Non-workspace nested package with its own lockfile WITHOUT CLI is refused even when
    #    the unrelated parent root lockfile contains @langchain/langgraph-cli.
    nested_sep = tmp_path / "nested-separate"
    nested_app = nested_sep / "apps" / "agent"
    (nested_app / "src").mkdir(parents=True)
    (nested_app / "src" / "graph.ts").write_text("export const graph = {};\n", encoding="utf-8")
    (nested_app / "langgraph.json").write_text(
        json.dumps({"node_version": "20", "graphs": {"a": "./src/graph.ts:graph"}}),
        encoding="utf-8",
    )
    (nested_sep / "package.json").write_text(
        json.dumps(
            {
                "name": "parent-root",
                "devDependencies": {"@langchain/langgraph-cli": "^0.1.20"},
            }
        ),
        encoding="utf-8",
    )
    (nested_sep / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "parent-root"},
                    "node_modules/@langchain/langgraph-cli": {"version": "0.1.20"},
                },
            }
        ),
        encoding="utf-8",
    )
    (nested_app / "package.json").write_text(
        json.dumps(
            {
                "name": "child-agent",
                "packageManager": "npm@10.8.2",
                "dependencies": {"@langchain/langgraph": "^0.2.0"},
            }
        ),
        encoding="utf-8",
    )
    (nested_app / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "child-agent"},
                    "node_modules/@langchain/langgraph": {"version": "0.2.0"},
                },
            }
        ),
        encoding="utf-8",
    )
    out_sep = tmp_path / "out-sep"
    out_sep.mkdir()
    refused_sep = accept_contract(
        _base_contract_payload(
            {
                "language": "node",
                "execution": "native",
                "workdir": "apps/agent",
                "command": ["./node_modules/.bin/langgraphjs", "dev"],
                "required_environment": {"agent": []},
            }
        ),
        out_sep,
        source_root=nested_sep,
        require_setup_contract=True,
    )
    assert not _is_accepted(refused_sep)
    assert "runtime_node_command_required" in _result_text(refused_sep)

    # 4. Workspace member with a nested lockfile defers layout rejection to compile
    #    (_node_workspace_root raises runtime_node_layout_unsupported -> installed is None).
    (npm_member / "package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "agent"}}}),
        encoding="utf-8",
    )
    assert _has_langgraphjs_cli_installed(npm_mono.resolve(), [npm_member.resolve()]) is None


def test_shared_node_callable_refusal_message_and_require_setup_contract_false(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.framework_servers import (
        NODE_CALLABLE_REFUSAL,
        NODE_CALLABLE_UNSUPPORTED_GUIDANCE,
        langgraphjs_cli_command_problem,
    )

    repo = _write_langgraphjs_repo(tmp_path / "repo", with_server_js=True)

    # 1. Shared message in framework_servers.langgraphjs_cli_command_problem.
    cli_msg = langgraphjs_cli_command_problem(
        repo,
        {
            "language": "node",
            "execution": "native",
            "command": ["./node_modules/.bin/langgraphjs", "dev"],
        },
    )
    assert cli_msg is not None
    assert NODE_CALLABLE_UNSUPPORTED_GUIDANCE in cli_msg

    # 2. Shared message across accept_contract (require_setup_contract=True AND False).
    for require_setup in (True, False):
        for lang in ("node", ""):
            out = tmp_path / f"out-callable-{require_setup}-{lang or 'empty'}"
            out.mkdir()
            res = accept_contract(
                _base_contract_payload(
                    {
                        "language": lang,
                        "execution": "auto",
                        "command": [],
                        "interface": {"kind": "callable", "protocol": "fi.alk"},
                        "required_environment": {"agent": []},
                    }
                ),
                out,
                source_root=repo,
                require_setup_contract=require_setup,
            )
            assert not _is_accepted(res)
            assert NODE_CALLABLE_REFUSAL in _result_text(res)

    # 3. require_setup_contract=False also includes runtime_node_command_required for
    #    uninstalled langgraphjs dev and npx @langchain/langgraph-cli dev.
    for bad_cmd in (
        ["npx", "@langchain/langgraph-cli", "dev"],
        ["./node_modules/.bin/langgraphjs", "dev"],
    ):
        out = tmp_path / f"out-nosetup-{bad_cmd[0].replace('/', '_')}"
        out.mkdir()
        res = accept_contract(
            _base_contract_payload(
                {
                    "language": "node",
                    "execution": "native",
                    "command": bad_cmd,
                    "required_environment": {"agent": []},
                }
            ),
            out,
            source_root=repo,
            require_setup_contract=False,
        )
        assert not _is_accepted(res)
        assert "runtime_node_command_required" in _result_text(res)
        assert NODE_CALLABLE_UNSUPPORTED_GUIDANCE in _result_text(res)

    # 4. require_setup_contract=False keeps mixed Python langgraph.json + Node repos
    #    accepted for language="" with Node commands (serving agent.py:graph via
    #    _callable_graph_without_callback), while require_setup_contract=True falls
    #    through to the LangGraph callable-entrypoint-missing refusal instead of
    #    NODE_CALLABLE_REFUSAL, and declared Node language or pure Node repos stay
    #    refused with NODE_CALLABLE_REFUSAL.
    from fi.alk.harness.tools import _callable_entrypoint_problem

    mixed = tmp_path / "mixed-py-lg-node-nosetup"
    mixed.mkdir()
    (mixed / "agent.py").write_text("graph = object()\n", encoding="utf-8")
    (mixed / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
    (mixed / "langgraph.json").write_text(
        json.dumps({"graphs": {"support": "./agent.py:graph"}}),
        encoding="utf-8",
    )
    (mixed / "package.json").write_text(
        json.dumps(
            {
                "name": "mixed-app",
                "packageManager": "npm@10.8.2",
                "scripts": {"start": "node server.js"},
                "dependencies": {"express": "^4.18.0"},
            }
        ),
        encoding="utf-8",
    )
    (mixed / "server.js").write_text(
        "const http = require('http');\nhttp.createServer((q, r) => r.end('ok')).listen(3000);\n",
        encoding="utf-8",
    )
    for idx, cmd in enumerate(
        (
            ["node", "server.js"],
            ["npm", "start"],
            ["npx", "tsx", "server.js"],
        )
    ):
        mixed_rt = Runtime(
            language="",
            execution="auto",
            command=cmd,
            interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
        )
        assert _callable_entrypoint_problem(mixed_rt, mixed, None, node_only=True) is None
        strict_problem = _callable_entrypoint_problem(
            mixed_rt, mixed, None, node_only=False
        )
        assert strict_problem is not None
        assert strict_problem != NODE_CALLABLE_REFUSAL
        assert strict_problem.partition(":")[0] == "callable-entrypoint-missing"

        out_ok = tmp_path / f"out-mixed-nosetup-ok-{idx}"
        out_ok.mkdir()
        mixed_ok = accept_contract(
            _base_contract_payload(
                {
                    "language": "",
                    "execution": "auto",
                    "command": cmd,
                    "interface": {"kind": "callable", "protocol": "fi.alk"},
                    "required_environment": {"agent": []},
                }
            ),
            out_ok,
            source_root=mixed,
            require_setup_contract=False,
        )
        assert _is_accepted(mixed_ok), f"expected acceptance for {cmd}: {mixed_ok}"

        # require_setup_contract=True refuses via callable-entrypoint-missing (not NODE_CALLABLE_REFUSAL).
        out_strict = tmp_path / f"out-mixed-setup-on-{idx}"
        out_strict.mkdir()
        mixed_strict = accept_contract(
            _base_contract_payload(
                {
                    "language": "",
                    "execution": "auto",
                    "command": cmd,
                    "interface": {"kind": "callable", "protocol": "fi.alk"},
                    "required_environment": {"agent": []},
                }
            ),
            out_strict,
            source_root=mixed,
            require_setup_contract=True,
        )
        assert not _is_accepted(mixed_strict)
        assert not (out_strict / "contract.json").exists()
        assert NODE_CALLABLE_REFUSAL not in _result_text(mixed_strict)

    # Pure Node repo with language="" and Node command still refuses with NODE_CALLABLE_REFUSAL.
    pure_node_rt = Runtime(
        language="",
        execution="auto",
        command=["node", "server.js"],
        interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
    )
    for node_only_flag in (False, True):
        assert (
            _callable_entrypoint_problem(
                pure_node_rt, repo, None, node_only=node_only_flag
            )
            == NODE_CALLABLE_REFUSAL
        )

    for declared_lang in ("node", "nodejs"):
        for require_setup in (False, True):
            out_decl = tmp_path / f"out-mixed-declared-{declared_lang}-{require_setup}"
            out_decl.mkdir()
            decl_refused = accept_contract(
                _base_contract_payload(
                    {
                        "language": declared_lang,
                        "execution": "auto",
                        "command": ["node", "server.js"],
                        "interface": {"kind": "callable", "protocol": "fi.alk"},
                        "required_environment": {"agent": []},
                    }
                ),
                out_decl,
                source_root=mixed,
                require_setup_contract=require_setup,
            )
            assert not _is_accepted(decl_refused)
            assert (
                _callable_entrypoint_problem(
                    Runtime(
                        language=declared_lang,
                        execution="auto",
                        command=["node", "server.js"],
                        interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
                    ),
                    mixed,
                    None,
                    node_only=not require_setup,
                )
                == NODE_CALLABLE_REFUSAL
            )

    # 5. require_setup_contract=False keeps Python callable (even without entrypoint) accepted.
    py_repo = tmp_path / "py-no-ep"
    py_repo.mkdir()
    (py_repo / "requirements.txt").write_text("openai\n", encoding="utf-8")
    out_py = tmp_path / "out-py-nosetup"
    out_py.mkdir()
    py_res = accept_contract(
        _base_contract_payload(
            {
                "language": "python",
                "execution": "auto",
                "command": [],
                "interface": {"kind": "callable", "protocol": "fi.alk"},
                "required_environment": {"agent": []},
            }
        ),
        out_py,
        source_root=py_repo,
        require_setup_contract=False,
    )
    assert _is_accepted(py_res), py_res

    # 5. Shared NODE_CALLABLE_REFUSAL across BOTH RUNTIME_PLAN and CHAT_INGRESS
    #    (covering runtime_repair.py:2925, :2960, :3157, :4622, :4636).
    base_runtime = Runtime(
        language="node",
        execution="native",
        command=["node", "server.js"],
        interface=RuntimeInterface(
            kind="http",
            protocol="json_template",
            port=3000,
            path="/chat",
            request_template={"message": "{{new_message_content}}"},
            response_path="reply",
        ),
    )
    contract_node = AgentContract(
        agent="js-graph-agent",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=base_runtime,
    )
    contract_untyped = AgentContract(
        agent="js-graph-agent",
        modality="chat",
        data_store=DataStore(kind="none"),
        runtime=base_runtime.model_copy(update={"language": ""}),
    )

    # RUNTIME_PLAN: Node runtime and JS langgraph.json both raise NODE_CALLABLE_REFUSAL.
    for lang in ("node", ""):
        with pytest.raises(ValueError) as exc_plan:
            validate_runtime_plan_patch(
                repo,
                contract_node,
                RuntimePlanPatch(
                    mode=RuntimeRepairMode.RUNTIME_PLAN,
                    base_contract_hash=_contract_hash(contract_node),
                    diagnostic_codes=("generated_runtime_plan_invalid",),
                    runtime=Runtime(
                        language=lang,
                        execution="auto",
                        command=[],
                        interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
                    ),
                    evidence_paths=("langgraph.json",),
                    summary="Attempt callable",
                ),
                allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
            )
        assert str(exc_plan.value) == NODE_CALLABLE_REFUSAL

    # CHAT_INGRESS: Node runtime (_validate_ingress_repair), direct _validate_ingress_callable,
    # and JS langgraph.json (_validate_ingress_callable) all raise NODE_CALLABLE_REFUSAL.
    from fi.alk.harness.runtime_repair import _validate_ingress_callable

    with pytest.raises(ValueError) as exc_direct:
        _validate_ingress_callable(
            repo.resolve(),
            Runtime(
                language="node",
                execution="auto",
                command=[],
                interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
            ),
            [(repo / "langgraph.json").resolve()],
        )
    assert str(exc_direct.value) == NODE_CALLABLE_REFUSAL

    for base_contract, lang in ((contract_node, "node"), (contract_untyped, "")):
        with pytest.raises(ValueError) as exc_ingress:
            validate_runtime_plan_patch(
                repo,
                base_contract,
                RuntimePlanPatch(
                    mode=RuntimeRepairMode.CHAT_INGRESS,
                    base_contract_hash=_contract_hash(base_contract),
                    diagnostic_codes=("chat_ingress_failed",),
                    runtime=Runtime(
                        language=lang,
                        execution="auto",
                        command=[],
                        interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
                    ),
                    evidence_paths=("langgraph.json",),
                    summary="Attempt ingress callable",
                ),
                allowed_diagnostic_codes={"chat_ingress_failed"},
                allow_ingress_repair=True,
            )
        assert str(exc_ingress.value) == NODE_CALLABLE_REFUSAL
