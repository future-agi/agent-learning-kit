"""Regression tests for Node/LangGraph.js CLI validation, Node callable refusal, and attribution."""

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
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_reasons import (
    REASON_BUCKETS,
    FailureReason,
    ReasonCode,
    build_failure_cause_payload,
    reason_of,
)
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
    lock_text = "# yarn lockfile v1\n\n@langchain/langgraph@^0.2.0:\n  version \"0.2.1\"\n"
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
        assert "runtime_node_command_required" in _result_text(result)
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
    ):
        dest = tmp_path / f"ok-{good_cmd[0].replace('/', '_')}"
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


def test_accept_contract_rejects_node_bun_and_langgraphjs_callable_but_keeps_python_langgraph(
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
            "language": "bun",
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
                "input": {"messages": [{"role": "user", "content": "{{new_message_content}}"}]},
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

    # 1. RUNTIME_PLAN mode: patching Node repo to callable (with or without clearing language) is rejected.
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

    # 2. CHAT_INGRESS mode: patching Node repo to callable is also rejected.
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


def test_bundle_author_node_callable_raises_typed_unsupported_chat_ingress_not_callback_missing(
    tmp_path: Path,
) -> None:
    repo = _write_langgraphjs_repo(tmp_path / "repo")

    # Native Node + callable without entrypoint MUST raise runtime_node_http_interface_required
    # with ReasonCode.UNSUPPORTED_CHAT_INGRESS (never callback_entrypoint_missing).
    with pytest.raises(BundleAuthorError, match="runtime_node_http_interface_required") as exc_info:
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
    assert exc_info.value.reason == FailureReason(
        code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
        owner=RepairOwner.UNSUPPORTED,
    )

    # Compose Node + callable/websocket ALSO carries ReasonCode.UNSUPPORTED_CHAT_INGRESS.
    compose_repo = _write_langgraphjs_repo(tmp_path / "compose", with_compose=True)
    with pytest.raises(BundleAuthorError, match="runtime_node_http_interface_required") as c_exc:
        resolve_environment_plan(
            compose_repo,
            _job(),
            contract_modality="chat",
            contract_interface_kind="callable",
            contract_runtime={
                "language": "node",
                "execution": "compose",
                "compose_file": "compose.yml",
                "service": "agent",
                "command": [],
                "interface": {"kind": "callable", "protocol": "fi.alk"},
            },
        )
    assert c_exc.value.reason == FailureReason(
        code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
        owner=RepairOwner.UNSUPPORTED,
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
    with pytest.raises(BundleAuthorError, match="runtime_node_http_interface_required") as b_exc:
        author_bundle_v2(
            source=repo,
            job=_job(),
            authoring=authoring,
            output=tmp_path / "bundle-out",
            include_scenarios=False,
        )
    assert b_exc.value.reason == FailureReason(
        code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
        owner=RepairOwner.UNSUPPORTED,
    )


def test_runtime_node_http_interface_required_rejects_with_zero_repair_loops_and_outside_scope(
    tmp_path: Path,
) -> None:
    # Prefix alias parsing (colon-delimited messages) maps to UNSUPPORTED_CHAT_INGRESS.
    for prefix in ("runtime_node_http_interface_required", "runtime_bun_http_interface_required"):
        parsed = reason_of(RuntimeError(f"{prefix}: callable unsupported for JS"))
        assert parsed == FailureReason(
            code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
            owner=RepairOwner.UNSUPPORTED,
        )
        assert REASON_BUCKETS[parsed.code] == "outside_scope"
        payload = build_failure_cause_payload(None, parsed, kit_version="0.0.0-test")
        assert payload["reason"]["code"] == "unsupported_chat_ingress"
        assert payload["reason"]["owner"] == "unsupported"
        # Bare message without ": " remains rejected by message parser (frozen rule).
        assert reason_of(RuntimeError(prefix)) is None

    # Wrapped RuntimeValidationError carrying the typed reason maps to unsupported_chat_ingress,
    # RepairOwner.UNSUPPORTED, retryable=False, RepairAction.REJECT with 0 repair attempts.
    bundle_err = BundleAuthorError(
        "runtime_node_http_interface_required",
        reason=FailureReason(
            code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
            owner=RepairOwner.UNSUPPORTED,
        ),
    )
    val_err = authoring_runtime_validation.RuntimeValidationError(
        "runtime",
        f"BundleAuthorError: {bundle_err}",
        reason=reason_of(bundle_err),
    )
    diag = authoring_runtime_validation._fallback_diagnostic(val_err)
    assert diag.code == "unsupported_chat_ingress"
    assert diag.owner is RepairOwner.UNSUPPORTED
    assert diag.retryable is False

    controller = RepairController()
    decision = controller.decide(
        CandidateObservation(
            candidate_hash="sha256:test",
            phase=RepairPhase.RUNTIME,
            diagnostics=(diag,),
        ),
        error=val_err,
    )
    assert decision.action is RepairAction.REJECT
    assert controller.history.runtime_patches_used == 0
    assert controller.history.environment_patches_used == 0

    source = tmp_path / "src"
    authoring = tmp_path / "auth"
    source.mkdir()
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    failure = authoring_runtime_validation.early_readiness_refusal(
        val_err,
        job=SimpleNamespace(metadata={}),
        source=source,
        authoring=authoring,
    )
    assert failure is not None
    assert failure.code == "unsupported_chat_ingress"
    assert failure.retryable is False
