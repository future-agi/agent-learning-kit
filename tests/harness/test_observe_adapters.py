"""Tests for ALK-6 observe adapters, trial snapshots, promote, budgets, and isolation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import features, kit_adapt, observe
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import (
    _NPM_INSTALL,
    _NPM_INSTALL_UNPINNED,
    _PNPM_INSTALL,
    _YARN1_INSTALL,
    _YARN_BERRY_INSTALL,
    EnvironmentPlanV2,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.contract import (
    AgentContract,
    Runtime,
    RuntimeInterface,
    write_contract,
)
from fi.alk.harness.diagnostics import HarnessDiagnostic, RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.input_requests import (
    InputPolicy,
    InputType,
    active_input_policy,
    question_id,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.repair_controller import RepairAction, RepairController


def _diag(code: str, *, component: str = "test") -> HarnessDiagnostic:
    return HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT
        if component == "chat_ingress"
        else HarnessStage.VALIDATING_ENVIRONMENT,
        component=component,
        code=code,
        message=f"failure {code}",
    )


def _job(
    *,
    alk_features: dict[str, bool] | None = None,
    input_requests_v1: bool = False,
) -> SimpleNamespace:
    meta: dict[str, Any] = {"generic_harness_v1": True}
    if alk_features is not None:
        meta["alk_features"] = alk_features
    if input_requests_v1:
        meta["input_requests"] = {"version": 1, "warm_seconds": 60}
    return SimpleNamespace(metadata=meta, scenario_count=1)


def _http_contract(command: list[str] | None = None) -> AgentContract:
    return AgentContract(
        agent="demo",
        one_liner="demo chat agent",
        modality="chat",
        runtime=Runtime(
            language="python",
            command=command or [],
            interface=RuntimeInterface(
                kind="http",
                protocol="json_template",
                port=8000,
                path="/chat",
                request_template={"message": "{{new_message_content}}"},
                response_path="reply",
            ),
        ),
    )


def test_observe_entrypoint_single_pass_adopts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "main_cli.py").write_text("print('cli')\n", encoding="utf-8")
    (source / "server.py").write_text("print('server')\n", encoding="utf-8")

    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("main_cli.py", "server.py"),
    )
    exc = RuntimeValidationError(
        "environment",
        "generated_runtime_entrypoint_ambiguous: multiple entrypoints",
        diagnostics=(_diag("unsupported_source_construct"),),
        reason=reason,
    )
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    tried: list[str | None] = []

    async def fake_validate(job: Any, _src: Path, auth: Path) -> int:
        # Trial answer must live in memory only, never persisted to observed.json mid-trial.
        obs_path = auth / observe.OBSERVED
        if obs_path.is_file():
            assert "answers" not in json.loads(obs_path.read_text(encoding="utf-8"))
        policy = active_input_policy() or InputPolicy.from_job(job, authoring=auth)
        choice = policy.entrypoint_choice()
        tried.append(choice)
        if choice == "server.py":
            return 1
        raise exc

    job = _job(alk_features={"observe_launch": True})
    ctx = kit_adapt.AdaptContext(
        job=job,
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveEntrypointAdapter()
    assert adapter.applies(ctx) is True
    result = asyncio.run(adapter(ctx))

    assert tried == ["main_cli.py", "server.py"]
    assert result is not None
    assert result.adapter == "observe_entrypoint"
    assert result.job is not None
    assert result.job.metadata["build_inputs"][qid]["value"] == "server.py"
    # Original job must not be mutated in place.
    assert "build_inputs" not in job.metadata
    saved = json.loads((authoring / observe.OBSERVED).read_text(encoding="utf-8"))
    assert saved["answers"][qid] == "server.py"


def test_observe_entrypoint_two_pass_narrows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("cli.py", "api_a.py", "api_b.py"),
    )
    exc = RuntimeValidationError(
        "environment",
        "generated_runtime_entrypoint_ambiguous: 3 candidates",
        diagnostics=(_diag("unsupported_source_construct"),),
        reason=reason,
    )
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")

    async def fake_validate(job: Any, _src: Path, auth: Path) -> int:
        policy = active_input_policy() or InputPolicy.from_job(job, authoring=auth)
        choice = policy.entrypoint_choice()
        if choice in {"api_a.py", "api_b.py"}:
            return 1
        raise exc

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}, input_requests_v1=True),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveEntrypointAdapter()
    result = asyncio.run(adapter(ctx))

    assert result is None
    saved = json.loads((authoring / observe.OBSERVED).read_text(encoding="utf-8"))
    assert saved["narrow"][qid] == ["api_a.py", "api_b.py"]
    assert "answers" not in saved


def test_observe_entrypoint_zero_pass_returns_none(tmp_path: Path) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    reason = FailureReason(
        code=ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("a.py", "b.py"),
    )
    exc = RuntimeValidationError(
        "environment",
        "callback_entrypoint_ambiguous: multiple callbacks",
        diagnostics=(_diag("unsupported_source_construct"),),
        reason=reason,
    )

    async def fake_validate(*_args: Any) -> int:
        raise exc

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveEntrypointAdapter()
    assert asyncio.run(adapter(ctx)) is None
    saved = json.loads((authoring / observe.OBSERVED).read_text(encoding="utf-8"))
    assert "answers" not in saved
    assert "narrow" not in saved
    assert saved["budget"]["candidates"] == 2


def test_observe_launcher_first_pass_wins_and_restores_on_failure(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    (source / "Procfile").write_text(
        "web: uvicorn bad_app:app --port 8000\n", encoding="utf-8"
    )
    (source / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn good_app:app --host 0.0.0.0 --port 8000\n",
        encoding="utf-8",
    )
    contract = _http_contract()
    write_contract(contract, authoring)
    initial_bytes = (authoring / "contract.json").read_bytes()

    exc = RuntimeValidationError(
        "environment",
        "dockerfile_command_unsupported: Dockerfile uses shell-form CMD",
        diagnostics=(_diag("unsupported_source_construct"),),
    )

    observed_commands: list[list[str]] = []

    async def fake_validate(_job: Any, _src: Path, auth: Path) -> int:
        loaded = AgentContract.model_validate_json(
            (auth / "contract.json").read_text(encoding="utf-8")
        )
        assert loaded.runtime is not None
        cmd = list(loaded.runtime.command)
        observed_commands.append(cmd)
        if "good_app:app" in cmd:
            return 1
        raise exc

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveLauncherAdapter()
    assert adapter.applies(ctx) is True
    adapted = asyncio.run(adapter(ctx))

    assert adapted == kit_adapt.Adapted(adapter="observe_launcher")
    assert observed_commands == [
        ["uvicorn", "bad_app:app", "--port", "{{PORT_agent}}"],
        ["uvicorn", "good_app:app", "--host", "0.0.0.0", "--port", "{{PORT_agent}}"],
    ]
    final_contract = AgentContract.model_validate_json(
        (authoring / "contract.json").read_text(encoding="utf-8")
    )
    assert final_contract.runtime is not None
    assert final_contract.runtime.command == [
        "uvicorn",
        "good_app:app",
        "--host",
        "0.0.0.0",
        "--port",
        "{{PORT_agent}}",
    ]

    # When every candidate fails, contract.json is restored byte-for-byte.
    write_contract(contract, authoring)
    initial_bytes = (authoring / "contract.json").read_bytes()

    async def always_fail(*_args: Any) -> int:
        raise exc

    ctx_fail = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=always_fail,
        headroom=lambda: 300.0,
    )
    assert asyncio.run(adapter(ctx_fail)) is None
    assert (authoring / "contract.json").read_bytes() == initial_bytes


def test_observe_build_output_trigger_and_promote_per_package_manager(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"build": "tsc"}}),
        encoding="utf-8",
    )

    unrelated_exc = RuntimeValidationError(
        "environment",
        "Error: Cannot find module 'lodash'",
        diagnostics=(_diag("unsupported_source_construct"),),
    )
    dist_exc = RuntimeValidationError(
        "environment",
        "Error: Cannot find module '/work/build/agent/dist/index.js'",
        diagnostics=(_diag("unsupported_source_construct"),),
    )

    async def noop_validate(*_args: Any) -> int:
        return 1

    adapter = observe.ObserveBuildOutputAdapter()
    ctx_unrelated = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=unrelated_exc,
        diagnostics=unrelated_exc.diagnostics,
        validate=noop_validate,
        headroom=lambda: 300.0,
    )
    assert adapter.applies(ctx_unrelated) is False

    ctx_dist = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=dist_exc,
        diagnostics=dist_exc.diagnostics,
        validate=noop_validate,
        headroom=lambda: 300.0,
    )
    assert adapter.applies(ctx_dist) is True
    res = asyncio.run(adapter(ctx_dist))
    assert res == kit_adapt.Adapted(adapter="observe_build_output")
    saved = json.loads((authoring / observe.OBSERVED).read_text(encoding="utf-8"))
    assert saved["build_script"] == {"agent": True}

    # Verify promote per package manager (and no-op without observed.json).
    empty_authoring = tmp_path / "empty_authoring"
    empty_authoring.mkdir()
    for install_cmd, expected_build_step in (
        (
            _NPM_INSTALL,
            ["env", "COREPACK_ENV_FILE=0", "corepack", "npm", "run", "build"],
        ),
        (
            _NPM_INSTALL_UNPINNED,
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "corepack",
                "npm",
                "run",
                "build",
            ],
        ),
        (_PNPM_INSTALL, ["pnpm", "run", "build"]),
        (_YARN1_INSTALL, ["yarn", "run", "build"]),
        (_YARN_BERRY_INSTALL, ["yarn", "run", "build"]),
    ):
        proc = SourceProcess(
            name="agent",
            working_directory=".",
            build_commands=[list(install_cmd)],
            run_command=["node", "dist/index.js"],
            user=ProcessUser.SVC_AGENT,
        )
        plan = EnvironmentPlanV2(
            packaging="process",
            control_service="agent",
            processes=(proc,),
            capabilities={},
            readiness=(),
        )
        # No-op without observed.json.
        assert observe.promote(plan, empty_authoring) is plan
        promoted = observe.promote(plan, authoring)
        assert promoted.processes[0].build_commands == [
            list(install_cmd),
            expected_build_step,
        ]
        # Idempotent on second call.
        assert observe.promote(promoted, authoring) is promoted


def test_observe_request_shape_fires_on_403_only_after_terminal_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    write_contract(_http_contract(), authoring)

    # Write a chat-readiness receipt with HTTP 403.
    readiness_dir = authoring / "generic-harness" / "chat-readiness"
    readiness_dir.mkdir(parents=True, exist_ok=True)
    (readiness_dir / "attempt1.json").write_text(
        json.dumps({"trace": {"status_code": 403, "failure_stage": "http"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_OBSERVE_REQUEST_SHAPE", "1")

    seen_variants: list[dict[str, str]] = []
    repair_calls = 0

    async def fake_validate(_job: Any, _src: Path, auth: Path) -> int:
        loaded = AgentContract.model_validate_json(
            (auth / "contract.json").read_text(encoding="utf-8")
        )
        assert loaded.runtime is not None and loaded.runtime.interface is not None
        headers = dict(loaded.runtime.interface.headers_template)
        seen_variants.append(headers)
        if headers.get("X-CSRFToken") == "{{csrftoken}}":
            return 1
        raise RuntimeValidationError(
            "environment",
            "HTTP target returned status 403",
            diagnostics=(_diag("chat_ingress_failed", component="chat_ingress"),),
        )

    # Part 1: On a non-terminal PATCH_ENVIRONMENT decision (budget=1, model repair returns a
    # valid RuntimePlanPatch that still fails 403), adapter must NOT fire on attempt 1, then
    # fires on attempt 2 once the controller hits terminal REJECT!
    from fi.alk.harness.repair_controller import RepairBudgets
    from fi.alk.harness.runtime_repair import RuntimePlanPatch, _contract_hash

    (source / "settings.py").write_text(
        'CORS_ALLOWED_ORIGINS = ["http://localhost:5173"]\n', encoding="utf-8"
    )

    async def fake_repair(*_args: Any) -> RuntimePlanPatch:
        nonlocal repair_calls
        repair_calls += 1
        current = AgentContract.model_validate_json(
            (authoring / "contract.json").read_text(encoding="utf-8")
        )
        assert current.runtime is not None and current.runtime.interface is not None
        patched_iface = current.runtime.interface.model_copy(
            update={"headers_template": {"Origin": "http://localhost:5173"}}
        )
        return RuntimePlanPatch(
            base_contract_hash=_contract_hash(current),
            runtime=current.runtime.model_copy(update={"interface": patched_iface}),
            evidence_paths=("settings.py",),
            diagnostic_codes=("chat_ingress_failed",),
            summary="try source origin first",
        )

    controller = RepairController(RepairBudgets(environment_patches=1))
    outcome = asyncio.run(
        validate_and_repair(
            _job(alk_features={"observe_request_shape": True}),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
        )
    )
    assert outcome is not None
    assert repair_calls == 1
    assert controller.history.decisions[0].action is RepairAction.PATCH_ENVIRONMENT
    assert controller.history.decisions[1].action is RepairAction.REJECT
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY
    assert any(h.get("X-CSRFToken") == "{{csrftoken}}" for h in seen_variants)


def test_budget_and_headroom_stop_trials(tmp_path: Path) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: uvicorn a:app --port 8000\n", encoding="utf-8"
    )
    (source / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn b:app --port 8000\n", encoding="utf-8"
    )
    write_contract(_http_contract(), authoring)
    exc = RuntimeValidationError(
        "environment",
        "dockerfile_command_unsupported: shell-form CMD",
        diagnostics=(_diag("unsupported_source_construct"),),
    )

    calls = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal calls
        calls += 1
        raise exc

    # Headroom == 0 stops before any trial runs.
    ctx_no_headroom = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 0.0,
    )
    assert asyncio.run(observe.ObserveLauncherAdapter()(ctx_no_headroom)) is None
    assert calls == 0

    # Budget exhaustion stops after the first trial.
    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    async def slow_validate(*_args: Any) -> int:
        nonlocal calls
        calls += 1
        now[0] += 700.0
        raise exc

    ctx_budget = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=slow_validate,
        headroom=lambda: 1000.0,
    )
    adapter = observe.ObserveLauncherAdapter(budget_s=600.0, clock=fake_clock)
    assert asyncio.run(adapter(ctx_budget)) is None
    assert calls == 1


def test_fixed_user_mode_skips_all_observe_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: uvicorn a:app --port 8000\n", encoding="utf-8"
    )
    write_contract(_http_contract(), authoring)

    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.FIXED_USER)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURES_ALL", "1")

    called = False

    async def fake_validate(*_args: Any) -> int:
        nonlocal called
        called = True
        return 1

    exc = RuntimeValidationError(
        "environment",
        "dockerfile_command_unsupported: shell-form CMD",
        diagnostics=(_diag("unsupported_source_construct"),),
    )
    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True, "observe_request_shape": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    observe_adapters = [
        adapter for adapter in kit_adapt.ADAPTERS if adapter.name.startswith("observe_")
    ]
    assert len(observe_adapters) == 4
    assert all(adapter.requires_isolation for adapter in observe_adapters)
    assert asyncio.run(kit_adapt.adapt(ctx)) is None
    assert called is False
    assert not (authoring / kit_adapt.LEDGER).exists()
    assert set(features.FEATURES) >= {"observe_launch", "observe_request_shape"}


def test_observe_entrypoint_resolves_real_langgraph_and_component_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-1: ObserveEntrypointAdapter resolves real _langgraph_entrypoint and _discovered_python_component."""
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    from fi.alk.harness.bundle_author_v2 import (
        BundleAuthorError,
        _discovered_python_component,
        _langgraph_entrypoint,
    )

    # Case A: real langgraph_graph_ambiguous path.
    lg_src = tmp_path / "lg_src"
    lg_auth = tmp_path / "lg_auth"
    lg_src.mkdir()
    lg_auth.mkdir()
    (lg_src / "cli_graph.py").write_text("graph = None\n", encoding="utf-8")
    (lg_src / "chat_graph.py").write_text("graph = object()\n", encoding="utf-8")
    (lg_src / "langgraph.json").write_text(
        json.dumps(
            {
                "graphs": {
                    "cli": "./cli_graph.py:graph",
                    "chat": "./chat_graph.py:graph",
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="langgraph_graph_ambiguous"):
        _langgraph_entrypoint(lg_src)

    lg_exc = RuntimeValidationError(
        "environment",
        "langgraph_graph_ambiguous: expected exactly one declared graph",
        diagnostics=(_diag("unsupported_source_construct"),),
    )

    async def validate_lg(_job: Any, src: Path, _auth: Path) -> int:
        chosen = _langgraph_entrypoint(src)
        if chosen == "chat_graph.py:graph":
            return 1
        raise lg_exc

    ctx_lg = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=lg_src,
        authoring=lg_auth,
        exc=lg_exc,
        diagnostics=lg_exc.diagnostics,
        validate=validate_lg,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveEntrypointAdapter()
    assert adapter.applies(ctx_lg) is True
    res_lg = asyncio.run(adapter(ctx_lg))
    assert res_lg is not None
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    assert res_lg.job is not None
    assert res_lg.job.metadata["build_inputs"][qid]["value"] == "chat_graph.py:graph"

    # Case B: real component_ambiguous path.
    comp_src = tmp_path / "comp_src"
    comp_auth = tmp_path / "comp_auth"
    (comp_src / "a").mkdir(parents=True)
    (comp_src / "b").mkdir(parents=True)
    comp_auth.mkdir()
    (comp_src / "a" / "agent.py").write_text("print('a')\n", encoding="utf-8")
    (comp_src / "b" / "agent.py").write_text("print('b')\n", encoding="utf-8")
    with pytest.raises(BundleAuthorError, match="component_ambiguous"):
        _discovered_python_component(comp_src)

    comp_exc = RuntimeValidationError(
        "environment",
        "component_ambiguous: expected exactly one agent.py",
        diagnostics=(_diag("unsupported_source_construct"),),
    )

    async def validate_comp(_job: Any, src: Path, _auth: Path) -> int:
        component, entry = _discovered_python_component(src)
        if (component / entry).resolve() == (src / "b" / "agent.py").resolve():
            return 1
        raise comp_exc

    ctx_comp = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=comp_src,
        authoring=comp_auth,
        exc=comp_exc,
        diagnostics=comp_exc.diagnostics,
        validate=validate_comp,
        headroom=lambda: 300.0,
    )
    assert adapter.applies(ctx_comp) is True
    res_comp = asyncio.run(adapter(ctx_comp))
    assert res_comp is not None
    assert res_comp.job is not None
    assert res_comp.job.metadata["build_inputs"][qid]["value"] == "b/agent.py"


def test_observe_launcher_does_not_trigger_on_compose_entrypoint_unsupported(
    tmp_path: Path,
) -> None:
    """P2-2: compose_entrypoint_unsupported cannot be fixed by a command-only patch."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "docker-compose.yml").write_text(
        "services:\n  api:\n    entrypoint: [uvicorn]\n    command: [app:app]\n",
        encoding="utf-8",
    )
    write_contract(_http_contract(), authoring)
    exc = RuntimeValidationError(
        "environment",
        "compose_entrypoint_unsupported: api declares an entrypoint",
        diagnostics=(_diag("unsupported_source_construct"),),
    )

    async def noop(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=noop,
        headroom=lambda: 300.0,
    )
    assert observe.ObserveLauncherAdapter().applies(ctx) is False


def test_observe_request_shape_ignores_stale_403_behind_newer_502_receipt(
    tmp_path: Path,
) -> None:
    """P2-3: Only the newest readable chat-readiness receipt determines the observed HTTP status."""
    import os

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    write_contract(_http_contract(), authoring)

    readiness_dir = authoring / "generic-harness" / "chat-readiness"
    readiness_dir.mkdir(parents=True, exist_ok=True)
    older = readiness_dir / "attempt1.json"
    older.write_text(
        json.dumps({"trace": {"status_code": 403, "failure_stage": "http"}}),
        encoding="utf-8",
    )
    os.utime(older, (1_000_000, 1_000_000))

    newer = readiness_dir / "attempt2.json"
    newer.write_text(
        json.dumps({"trace": {"status_code": 502, "failure_stage": "http"}}),
        encoding="utf-8",
    )
    os.utime(newer, (2_000_000, 2_000_000))

    exc = RuntimeValidationError(
        "environment",
        "provider unconfigured",
        diagnostics=(_diag("chat_ingress_failed", component="chat_ingress"),),
    )

    async def noop(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_request_shape": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=noop,
        headroom=lambda: 300.0,
    )
    assert observe.ObserveRequestShapeAdapter().applies(ctx) is False


def test_observe_launcher_v6e_zero_candidates_applies_logs_and_runs_zero_trials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1 (V-6e): when all launcher candidates are dropped, applies() is True and __call__ logs 0 candidates."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: npx serve && node app.js\n", encoding="utf-8"
    )
    write_contract(_http_contract(), authoring)

    exc = RuntimeValidationError(
        "environment",
        "runtime_http_command_missing: set runtime.command",
        diagnostics=(_diag("unsupported_source_construct"),),
    )
    trials = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal trials
        trials += 1
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveLauncherAdapter()
    assert adapter.applies(ctx) is True
    assert asyncio.run(adapter(ctx)) is None
    assert trials == 0
    captured = capsys.readouterr()
    assert "kit adaptation: observe_launcher 0 candidates" in captured.out


def test_observe_request_shape_v6c_django_403_credential_missing_with_existing_get_setup(
    tmp_path: Path,
) -> None:
    """V-6c live Django CSRF shape: credential_missing + 403 receipt + existing GET / (capture={})."""
    from fi.alk.harness.chat_readiness import _failure_code
    from fi.alk.harness.contract import RuntimeHttpSetupRequest

    # Pin real chat_readiness._failure_code mappings for all four statuses.
    assert _failure_code({"status_code": 401, "failure_stage": "http"}) == (
        "credential_missing"
    )
    assert _failure_code({"status_code": 403, "failure_stage": "http"}) == (
        "credential_missing"
    )
    assert _failure_code({"status_code": 415, "failure_stage": "http"}) == (
        "chat_ingress_configuration_invalid"
    )
    assert _failure_code({"status_code": 422, "failure_stage": "http"}) == (
        "chat_ingress_configuration_invalid"
    )

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    base = _http_contract()
    assert base.runtime is not None and base.runtime.interface is not None
    contract = base.model_copy(
        update={
            "runtime": base.runtime.model_copy(
                update={
                    "interface": base.runtime.interface.model_copy(
                        update={
                            "setup_requests": [
                                RuntimeHttpSetupRequest(
                                    method="GET", path="/", capture={}
                                )
                            ]
                        }
                    )
                }
            )
        }
    )
    write_contract(contract, authoring)

    readiness_dir = authoring / "generic-harness" / "chat-readiness"
    readiness_dir.mkdir(parents=True, exist_ok=True)
    (readiness_dir / "attempt1.json").write_text(
        json.dumps(
            {
                "trace": {
                    "status_code": 403,
                    "failure_stage": "http",
                    "error": "HTTP target returned status 403: CSRF verification failed",
                }
            }
        ),
        encoding="utf-8",
    )

    diag_code = _failure_code({"status_code": 403, "failure_stage": "http"})
    exc = RuntimeValidationError(
        "environment",
        "HTTP target returned status 403: CSRF verification failed",
        diagnostics=(_diag(diag_code, component="chat_ingress"),),
    )

    async def fake_validate(_job: Any, _src: Path, auth: Path) -> int:
        loaded = AgentContract.model_validate_json(
            (auth / "contract.json").read_text(encoding="utf-8")
        )
        assert loaded.runtime is not None and loaded.runtime.interface is not None
        iface = loaded.runtime.interface
        if (
            iface.headers_template.get("X-CSRFToken") == "{{csrftoken}}"
            and len(iface.setup_requests) == 1
            and iface.setup_requests[0].method == "GET"
            and iface.setup_requests[0].path == "/"
            and iface.setup_requests[0].capture == {"csrftoken": "cookie:csrftoken"}
        ):
            return 1
        raise exc

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_request_shape": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    adapter = observe.ObserveRequestShapeAdapter()
    assert adapter.applies(ctx) is True
    result = asyncio.run(adapter(ctx))
    assert result == kit_adapt.Adapted(adapter="observe_request_shape")

    final = AgentContract.model_validate_json(
        (authoring / "contract.json").read_text(encoding="utf-8")
    )
    assert final.runtime is not None and final.runtime.interface is not None
    assert len(final.runtime.interface.setup_requests) == 1
    assert final.runtime.interface.setup_requests[0].capture == {
        "csrftoken": "cookie:csrftoken"
    }
    assert final.runtime.interface.headers_template == {"X-CSRFToken": "{{csrftoken}}"}


def test_trial_timeout_logs_warning_and_aborts_remaining_candidates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """P1-14: Never cancel validate mid-flight; finish to_thread cleanly, restore contract, then stop."""
    import logging
    import time as time_mod

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: uvicorn slow_app:app --port 8000\n", encoding="utf-8"
    )
    (source / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn second_app:app --port 8000\n", encoding="utf-8"
    )
    contract = _http_contract()
    write_contract(contract, authoring)
    initial_bytes = (authoring / "contract.json").read_bytes()

    exc = RuntimeValidationError(
        "environment",
        "dockerfile_command_unsupported: shell-form CMD",
        diagnostics=(_diag("unsupported_source_construct"),),
    )
    started_commands: list[list[str]] = []
    worker_finished = False
    contract_intact_at_thread_exit = False
    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    async def slow_to_thread_validate(_job: Any, _src: Path, auth: Path) -> int:
        nonlocal worker_finished, contract_intact_at_thread_exit

        def _blocking_provision() -> None:
            nonlocal worker_finished, contract_intact_at_thread_exit
            loaded = AgentContract.model_validate_json(
                (auth / "contract.json").read_text(encoding="utf-8")
            )
            assert loaded.runtime is not None
            started_commands.append(list(loaded.runtime.command))
            # Simulate a slow provisioning run that exceeds the 600s observe budget
            # while occupying a worker thread (must NOT be abandoned mid-flight).
            time_mod.sleep(0.05)
            now[0] += 650.0
            after = AgentContract.model_validate_json(
                (auth / "contract.json").read_text(encoding="utf-8")
            )
            contract_intact_at_thread_exit = (
                after.runtime is not None and "slow_app:app" in after.runtime.command
            )
            worker_finished = True

        await asyncio.to_thread(_blocking_provision)
        raise exc

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=slow_to_thread_validate,
        headroom=lambda: 300.0,
    )
    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.observe"):
        res = asyncio.run(observe.ObserveLauncherAdapter(clock=fake_clock)(ctx))

    assert res is None
    # Worker thread ran to clean completion while contract.json still held its patch.
    assert worker_finished is True
    assert contract_intact_at_thread_exit is True
    # Only the first candidate ran; the second candidate MUST NOT start once budget is exhausted.
    assert len(started_commands) == 1
    assert "slow_app:app" in started_commands[0]
    # contract.json is restored ONLY after the worker thread finished cleanly.
    assert (authoring / "contract.json").read_bytes() == initial_bytes
    assert any(
        "exhausted observe budget/headroom" in rec.message for rec in caplog.records
    )

    # Also prove headroom <= 0 before starting skips candidate 1, sets state.timed_out, and logs warning.
    caplog.clear()
    cands = observe.launch_candidates(source, contract)
    state = observe._TrialState(budget_s=600.0)
    zero_headroom_calls = 0

    async def should_not_run(*_args: Any) -> int:
        nonlocal zero_headroom_calls
        zero_headroom_calls += 1
        return 1

    ctx_zero = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=should_not_run,
        headroom=lambda: 0.0,
    )
    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.observe"):
        passed = asyncio.run(
            observe.trial(ctx_zero, cands[0], clock=fake_clock, state=state)
        )
    assert passed is False
    assert state.timed_out is True
    assert zero_headroom_calls == 0
    assert any("budget/headroom exhausted" in rec.message for rec in caplog.records)


def test_trial_unexpected_error_logs_warning_and_aborts_remaining_candidates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """P1-14: Unexpected non-validation exceptions are logged at warning and abort remaining trials."""
    import logging

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: uvicorn a:app --port 8000\n", encoding="utf-8"
    )
    (source / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn b:app --port 8000\n", encoding="utf-8"
    )
    write_contract(_http_contract(), authoring)
    exc = RuntimeValidationError(
        "environment",
        "dockerfile_command_unsupported: shell-form CMD",
        diagnostics=(_diag("unsupported_source_construct"),),
    )
    calls = 0

    async def buggy_validate(*_args: Any) -> int:
        nonlocal calls
        calls += 1
        raise KeyError("unexpected programming bug")

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=buggy_validate,
        headroom=lambda: 300.0,
    )
    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.observe"):
        res = asyncio.run(observe.ObserveLauncherAdapter()(ctx))

    assert res is None
    assert calls == 1
    assert any("unexpected KeyError" in rec.message for rec in caplog.records)


def test_cumulative_job_budget_caps_candidates_and_seconds_across_adapters(
    tmp_path: Path,
) -> None:
    """Per-job 600s / 4-candidate budget persists in observed.json across adapter invocations."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: uvicorn a:app --port 8000\n", encoding="utf-8"
    )
    (source / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn b:app --port 8000\n", encoding="utf-8"
    )
    (source / "c.js").write_text("console.log('c');\n", encoding="utf-8")
    (source / "package.json").write_text(
        json.dumps({"scripts": {"start": "node c.js --port 8000"}}),
        encoding="utf-8",
    )
    write_contract(_http_contract(), authoring)

    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    launcher_exc = RuntimeValidationError(
        "environment",
        "dockerfile_command_unsupported: shell-form CMD",
        diagnostics=(_diag("unsupported_source_construct"),),
    )
    launcher_calls = 0

    async def fail_launcher(*_args: Any) -> int:
        nonlocal launcher_calls
        launcher_calls += 1
        now[0] += 120.0
        raise launcher_exc

    ctx_launch = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True, "observe_request_shape": True}),
        source=source,
        authoring=authoring,
        exc=launcher_exc,
        diagnostics=launcher_exc.diagnostics,
        validate=fail_launcher,
        headroom=lambda: 1000.0,
    )
    assert (
        asyncio.run(observe.ObserveLauncherAdapter(clock=fake_clock)(ctx_launch))
        is None
    )
    assert launcher_calls == 3

    saved = json.loads((authoring / observe.OBSERVED).read_text(encoding="utf-8"))
    assert saved["budget"]["candidates"] == 3
    assert saved["budget"]["seconds"] == pytest.approx(360.0)

    # Next adapter in the SAME job only gets 1 remaining candidate (4 - 3 = 1).
    req_exc = RuntimeValidationError(
        "environment",
        "HTTP target returned status 403",
        diagnostics=(_diag("chat_ingress_failed", component="chat_ingress"),),
    )
    req_calls = 0

    async def fail_req(*_args: Any) -> int:
        nonlocal req_calls
        req_calls += 1
        now[0] += 10.0
        raise req_exc

    ctx_req = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True, "observe_request_shape": True}),
        source=source,
        authoring=authoring,
        exc=req_exc,
        diagnostics=req_exc.diagnostics,
        validate=fail_req,
        headroom=lambda: 1000.0,
    )
    assert (
        asyncio.run(observe.ObserveRequestShapeAdapter(clock=fake_clock)(ctx_req))
        is None
    )
    assert req_calls == 1

    # Once 4 candidates are consumed, another adapter runs 0 trials.
    assert (
        asyncio.run(observe.ObserveRequestShapeAdapter(clock=fake_clock)(ctx_req))
        is None
    )
    assert req_calls == 1


def test_observe_entrypoint_never_adopts_when_options_untried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: ObserveEntrypointAdapter must only adopt when EVERY option was tested."""
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")

    # Case 1: shared job budget already has 3 of 4 slots used -> only 1 of 3 options tested.
    src1 = tmp_path / "src1"
    auth1 = tmp_path / "auth1"
    src1.mkdir()
    auth1.mkdir()
    obs1 = auth1 / observe.OBSERVED
    obs1.parent.mkdir(parents=True, exist_ok=True)
    obs1.write_text(
        json.dumps({"budget": {"seconds": 10.0, "candidates": 3}}), encoding="utf-8"
    )
    exc1 = RuntimeValidationError(
        "environment",
        "generated_runtime_entrypoint_ambiguous: 3 options",
        diagnostics=(_diag("unsupported_source_construct"),),
        reason=FailureReason(
            code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
            owner=RepairOwner.SOURCE,
            candidates=("a.py", "b.py", "c.py"),
        ),
    )

    async def all_pass(*_args: Any) -> int:
        return 1

    ctx1 = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=src1,
        authoring=auth1,
        exc=exc1,
        diagnostics=exc1.diagnostics,
        validate=all_pass,
        headroom=lambda: 300.0,
    )
    assert asyncio.run(observe.ObserveEntrypointAdapter()(ctx1)) is None
    saved1 = json.loads(obs1.read_text(encoding="utf-8"))
    assert "answers" not in saved1

    # Case 2: 5 options (> MAX_CANDIDATES=4), 1 passes, 3 fail, 5th untried -> narrow, don't adopt.
    src2 = tmp_path / "src2"
    auth2 = tmp_path / "auth2"
    src2.mkdir()
    auth2.mkdir()
    exc2 = RuntimeValidationError(
        "environment",
        "generated_runtime_entrypoint_ambiguous: 5 options",
        diagnostics=(_diag("unsupported_source_construct"),),
        reason=FailureReason(
            code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
            owner=RepairOwner.SOURCE,
            candidates=("a.py", "b.py", "c.py", "d.py", "e.py"),
        ),
    )

    async def only_a_passes(job: Any, _src: Path, auth: Path) -> int:
        policy = active_input_policy() or InputPolicy.from_job(job, authoring=auth)
        if policy.entrypoint_choice() == "a.py":
            return 1
        raise exc2

    ctx2 = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=src2,
        authoring=auth2,
        exc=exc2,
        diagnostics=exc2.diagnostics,
        validate=only_a_passes,
        headroom=lambda: 300.0,
    )
    assert asyncio.run(observe.ObserveEntrypointAdapter()(ctx2)) is None
    saved2 = json.loads((auth2 / observe.OBSERVED).read_text(encoding="utf-8"))
    assert "answers" not in saved2
    assert saved2["narrow"][qid] == ["a.py", "e.py"]

    # Case 3: cli.py fails, a.py passes, b.py times out -> narrow to [a.py, b.py], don't adopt.
    src3 = tmp_path / "src3"
    auth3 = tmp_path / "auth3"
    src3.mkdir()
    auth3.mkdir()
    exc3 = RuntimeValidationError(
        "environment",
        "generated_runtime_entrypoint_ambiguous: 3 options",
        diagnostics=(_diag("unsupported_source_construct"),),
        reason=FailureReason(
            code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
            owner=RepairOwner.SOURCE,
            candidates=("cli.py", "a.py", "b.py"),
        ),
    )

    async def timeout_on_b(job: Any, _src: Path, auth: Path) -> int:
        policy = active_input_policy() or InputPolicy.from_job(job, authoring=auth)
        choice = policy.entrypoint_choice()
        if choice == "a.py":
            return 1
        if choice == "b.py":
            raise TimeoutError("timed out on b.py")
        raise exc3

    ctx3 = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=src3,
        authoring=auth3,
        exc=exc3,
        diagnostics=exc3.diagnostics,
        validate=timeout_on_b,
        headroom=lambda: 300.0,
    )
    assert asyncio.run(observe.ObserveEntrypointAdapter()(ctx3)) is None
    saved3 = json.loads((auth3 / observe.OBSERVED).read_text(encoding="utf-8"))
    assert "answers" not in saved3
    assert saved3["narrow"][qid] == ["a.py", "b.py"]


def test_trial_keeps_entrypoint_answer_in_memory_without_writing_observed_json(
    tmp_path: Path,
) -> None:
    """P2: mid-trial crash must not leave an untested entrypoint answer in observed.json."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")

    seen_choice: list[str | None] = []

    async def crash_mid_trial(_job: Any, _src: Path, auth: Path) -> int:
        assert not (auth / observe.OBSERVED).exists()
        policy = active_input_policy()
        seen_choice.append(policy.entrypoint_choice() if policy else None)
        raise SystemExit(137)

    ctx = kit_adapt.AdaptContext(
        job=_job(alk_features={"observe_launch": True}),
        source=source,
        authoring=authoring,
        exc=RuntimeError("ambiguous"),
        diagnostics=(),
        validate=crash_mid_trial,
        headroom=lambda: 300.0,
    )
    cand = observe.Candidate(
        label="entrypoint:app.py",
        origin="app.py",
        patch=None,
        answer=(qid, "app.py"),
    )
    with pytest.raises(SystemExit):
        asyncio.run(observe.trial(ctx, cand))

    assert seen_choice == ["app.py"]
    assert not (authoring / observe.OBSERVED).exists()
