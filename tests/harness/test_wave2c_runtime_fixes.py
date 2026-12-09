"""Focused unit tests for Wave 2C runtime fixes:
1. Offline/no-sync enforcement for ``uv run`` and ``npx`` commands.
2. Subprocess/Streamlit adapter timeout headroom, ``X-ALK-Turn-Timeout`` header,
   and routing ``chat_ingress_timeout`` to ``runtime_repair``.
3. Allowing missing-CLI / ``required_environment`` / editable-install fixes in
   ``chat_ingress`` and readiness repair while preserving policy boundaries.
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from fi.alk.harness import (
    authoring_runtime_validation,
    bundle_author_v2,
    streamlit_http_adapter,
)
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    HarnessStage,
    RepositorySource,
    SourceKind,
)
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairBudgets,
    RepairController,
    RepairPhase,
)
from fi.alk.harness.runtime_repair import (
    RuntimePlanPatch,
    _contract_hash,
    validate_runtime_plan_patch,
)


def _fake_job(connector: str = "auto") -> HarnessJob:
    return HarnessJob(
        job_id="wave2c-job",
        run_id="wave2c-run",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY, local_path="/tmp/repo"
        ),
        agent=AgentConnection(connector=connector),
    )


# ---------------------------------------------------------------------------
# Fix 1: Prevent runtime network fetches for `uv run` and `npx`
# ---------------------------------------------------------------------------


def test_offline_uv_run_command_inserts_offline_and_no_sync_idempotently() -> None:
    rewritten = bundle_author_v2._offline_uv_run_command(
        ["uv", "run", "python", "foo.py", "--prompt", "{{user_message}}"]
    )
    assert rewritten == [
        "uv",
        "run",
        "--offline",
        "--no-sync",
        "python",
        "foo.py",
        "--prompt",
        "{{user_message}}",
    ]
    # Idempotent if already rewritten
    assert bundle_author_v2._offline_uv_run_command(rewritten) == rewritten
    # Works with absolute path to uv
    assert bundle_author_v2._offline_uv_run_command(
        ["/usr/local/bin/uv", "run", "python", "foo.py"]
    ) == ["/usr/local/bin/uv", "run", "--offline", "--no-sync", "python", "foo.py"]
    # Does not duplicate --offline when only --offline was present
    assert bundle_author_v2._offline_uv_run_command(
        ["uv", "run", "--offline", "python", "foo.py"]
    ) == ["uv", "run", "--no-sync", "--offline", "python", "foo.py"]
    # Leaves non-uv commands untouched
    assert bundle_author_v2._offline_uv_run_command(["python", "foo.py"]) == [
        "python",
        "foo.py",
    ]


def test_uv_run_command_adapter_rewrites_subprocess_command(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="cua-sample"\nversion="0.1.0"\n', encoding="utf-8"
    )
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "sdk_booking.py").write_text(
        "print('booked')\n", encoding="utf-8"
    )
    plan = bundle_author_v2.resolve_environment_plan(
        tmp_path,
        _fake_job(),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": [
                "uv",
                "run",
                "python",
                "examples/sdk_booking.py",
                "--prompt",
                "{{user_message}}",
            ],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        },
        environment_needs=["browser"],
    )
    agent = next(proc for proc in plan.processes if proc.name == "agent")
    assert json.loads(agent.environment["ALK_SUBPROCESS_COMMAND"]) == [
        "uv",
        "run",
        "--offline",
        "--no-sync",
        "python",
        "examples/sdk_booking.py",
        "--prompt",
        "{{user_message}}",
    ]
    assert agent.environment["ALK_SUBPROCESS_TIMEOUT_SECONDS"] == "540"


def test_offline_npx_command_and_node_env_offline_flag(tmp_path: Path) -> None:
    assert bundle_author_v2._offline_npx_command(["npx", "tsx", "cli.ts"]) == [
        "npx",
        "--no-install",
        "tsx",
        "cli.ts",
    ]
    assert bundle_author_v2._offline_npx_command(
        ["npx", "--no-install", "tsx", "cli.ts"]
    ) == ["npx", "--no-install", "tsx", "cli.ts"]
    assert bundle_author_v2._offline_npx_command(["npx", "--no", "tsx", "cli.ts"]) == [
        "npx",
        "--no",
        "tsx",
        "cli.ts",
    ]

    # Standalone pnpm package with command adapter
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "stagehand-agent", "packageManager": "pnpm@9.15.4"}),
        encoding="utf-8",
    )
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (tmp_path / "cli.ts").write_text("console.log('ok')\n", encoding="utf-8")

    plan = bundle_author_v2.resolve_environment_plan(
        tmp_path,
        _fake_job(),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime={
            "language": "node",
            "execution": "native",
            "command": ["npx", "tsx", "cli.ts"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        },
        environment_needs=["browser"],
    )
    agent = next(proc for proc in plan.processes if proc.name == "agent")
    assert json.loads(agent.environment["ALK_SUBPROCESS_COMMAND"]) == [
        "npx",
        "--no-install",
        "tsx",
        "cli.ts",
    ]
    assert agent.environment["npm_config_offline"] == "true"
    assert agent.environment["ALK_SUBPROCESS_TIMEOUT_SECONDS"] == "540"


# ---------------------------------------------------------------------------
# Fix 2: Adapter timeout headroom, X-ALK-Turn-Timeout, and ingress timeout routing
# ---------------------------------------------------------------------------


def test_adapter_surface_timeout_headroom_constants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(["echo", "ok"]))
    import fi.alk.harness.subprocess_http_adapter as subprocess_http_adapter

    assert subprocess_http_adapter.SURFACE_SUBPROCESS_TIMEOUT_SECONDS == 540.0
    assert streamlit_http_adapter.SURFACE_SUBPROCESS_TIMEOUT_SECONDS == 540.0
    assert streamlit_http_adapter.DEFAULT_STREAMLIT_TIMEOUT_SECONDS == 540.0


def test_subprocess_http_adapter_respects_turn_timeout_header_and_surfaces_stdout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hanger = tmp_path / "prompt_key.py"
    hanger.write_text(
        "import sys, time\n"
        "print('Please enter your OpenAI API key:', flush=True)\n"
        "print('waiting for interactive stdin', file=sys.stderr, flush=True)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps([sys.executable, str(hanger)]))
    monkeypatch.setenv("ALK_SUBPROCESS_TIMEOUT_SECONDS", "60")
    import fi.alk.harness.subprocess_http_adapter as subprocess_http_adapter

    mod = importlib.reload(subprocess_http_adapter)

    server = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/invoke",
            data=json.dumps({"new_message": {"role": "user", "content": "Hello"}}).encode(
                "utf-8"
            ),
            headers={
                "Content-Type": "application/json",
                "X-ALK-Turn-Timeout": "0.4",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        elapsed = time.monotonic() - started
        assert exc_info.value.code == 500
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert elapsed < 4.0
        assert "submitted command timed out after" in body["error"]
        assert "Please enter your OpenAI API key:" in body["error"]
        assert "waiting for interactive stdin" in body["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_streamlit_adapter_turn_timeout_header_resolution() -> None:
    assert streamlit_http_adapter._resolve_turn_timeout(540.0, None) == 540.0
    assert streamlit_http_adapter._resolve_turn_timeout(540.0, "210") == 210.0
    assert streamlit_http_adapter._resolve_turn_timeout(120.0, "210") == 120.0
    assert streamlit_http_adapter._resolve_turn_timeout(540.0, "not-a-number") == 540.0
    assert streamlit_http_adapter._resolve_turn_timeout(540.0, "-5") == 540.0


def test_readiness_probe_timeout_and_headers_for_command_vs_http() -> None:
    job = _fake_job()
    surface_contract = AgentContract(
        agent="stagehand",
        environment_needs=["browser"],
        runtime=Runtime(
            language="node",
            execution="native",
            command=["npx", "tsx", "cli.ts"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    timeout, headers = authoring_runtime_validation._readiness_probe_timeout_and_headers(
        job, surface_contract, surface_contract.runtime.interface
    )
    assert timeout == 240.0
    assert headers == {"X-ALK-Turn-Timeout": "210"}

    http_interface = RuntimeInterface(kind="http", port=8080, path="/chat")
    http_timeout, http_headers = (
        authoring_runtime_validation._readiness_probe_timeout_and_headers(
            job, surface_contract, http_interface
        )
    )
    assert http_timeout == 600.0
    assert http_headers is None


def test_chat_ingress_timeout_routes_to_runtime_repair_after_retries() -> None:
    diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_timeout",
        message="Chat ingress request timed out with a 240s deadline",
    )
    assert authoring_runtime_validation._needs_runtime_plan_repair((diag,))

    controller = RepairController(
        RepairBudgets(infrastructure_retries_per_candidate=2, environment_patches=2)
    )
    obs = CandidateObservation(
        candidate_hash="cand-1",
        phase=RepairPhase.ENVIRONMENT,
        diagnostics=(diag,),
    )
    assert controller.decide(obs).action is RepairAction.RETRY_INFRASTRUCTURE
    assert controller.decide(obs).action is RepairAction.RETRY_INFRASTRUCTURE
    assert controller.decide(obs).action is RepairAction.PATCH_ENVIRONMENT


# ---------------------------------------------------------------------------
# Fix 3: Allow missing-CLI / required_environment / editable-install in repair
# ---------------------------------------------------------------------------


def _agent_s_fixture(tmp_path: Path) -> AgentContract:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="gui-agents"\nversion="0.1.0"\n'
        '[project.scripts]\nagent_s="gui_agents.s3.cli_app:main"\n'
        '[project.optional-dependencies]\nvision=["pillow"]\n',
        encoding="utf-8",
    )
    mod_dir = tmp_path / "gui_agents" / "s3"
    mod_dir.mkdir(parents=True)
    (tmp_path / "gui_agents" / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "cli_app.py").write_text("def main():\n    print('ok')\n", encoding="utf-8")
    return AgentContract(
        agent="agent-s",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["agent_s", "--task", "{{user_message}}"],
            required_environment={},
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )


def test_ingress_repair_allows_missing_cli_python_module_editable_install_and_env(
    tmp_path: Path,
) -> None:
    contract = _agent_s_fixture(tmp_path)
    patch = RuntimePlanPatch(
        mode="chat_ingress",
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={
                "command": [
                    "python",
                    "-m",
                    "gui_agents.s3.cli_app",
                    "--task",
                    "{{user_message}}",
                ],
                "install": "pip install -e .",
                "extras": ["vision"],
                "required_environment": {
                    "agent": ["OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"]
                },
            }
        ),
        evidence_paths=("pyproject.toml", "gui_agents/s3/cli_app.py"),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Run cli_app via python -m, editable install, and declare OPENAI_API_KEY.",
    )
    repaired = validate_runtime_plan_patch(
        tmp_path,
        contract,
        patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=True,
    )
    assert repaired.runtime.command[:3] == ["python", "-m", "gui_agents.s3.cli_app"]
    assert repaired.runtime.install == "pip install -e ."
    assert repaired.runtime.extras == ["vision"]
    assert repaired.runtime.required_environment == {
        "agent": ["OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"]
    }


def test_ingress_repair_allows_required_env_only_addition_on_timeout(
    tmp_path: Path,
) -> None:
    (tmp_path / "cli.ts").write_text("process.env.OPENAI_API_KEY\n", encoding="utf-8")
    contract = AgentContract(
        agent="stagehand",
        runtime=Runtime(
            language="node",
            execution="native",
            command=["npx", "tsx", "cli.ts"],
            required_environment={},
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    patch = RuntimePlanPatch(
        mode="chat_ingress",
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={
                "required_environment": {"agent": ["OPENAI_API_KEY", "CUSTOM_TOKEN"]}
            }
        ),
        evidence_paths=("cli.ts",),
        diagnostic_codes=("chat_ingress_timeout",),
        summary="Declare required OPENAI_API_KEY so CLI does not hang prompting for key.",
    )
    repaired = validate_runtime_plan_patch(
        tmp_path,
        contract,
        patch,
        allowed_diagnostic_codes={"chat_ingress_timeout"},
        available_secret_aliases=frozenset({"CUSTOM_TOKEN"}),
        allow_ingress_repair=True,
    )
    assert repaired.runtime.required_environment == {
        "agent": ["OPENAI_API_KEY", "CUSTOM_TOKEN"]
    }


@pytest.mark.parametrize(
    "disallowed_update",
    [
        {"language": "node"},
        {
            "execution": "compose",
            "compose_file": "docker-compose.yml",
            "service": "agent",
        },
        {"execution": "docker", "dockerfile": "Dockerfile.evil"},
        {"platform": "linux/arm64"},
        {"context_excludes": ["gui_agents"]},
        {"install": "pip install arbitrary-pkg"},
        {"required_environment": {"agent": ["UNDECLARED_RANDOM_VAR"]}},
    ],
)
def test_ingress_repair_still_rejects_disallowed_mutations(
    tmp_path: Path, disallowed_update: dict[str, object]
) -> None:
    contract = _agent_s_fixture(tmp_path)
    patch = RuntimePlanPatch(
        mode="chat_ingress",
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={
                "command": [
                    "python",
                    "-m",
                    "gui_agents.s3.cli_app",
                    "--task",
                    "{{user_message}}",
                ],
                **disallowed_update,
            }
        ),
        evidence_paths=("pyproject.toml", "gui_agents/s3/cli_app.py"),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Attempt disallowed mutation.",
    )
    with pytest.raises(ValueError, match="runtime_repair_ingress_runtime_changed"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            allow_ingress_repair=True,
        )


def test_readiness_repair_allows_standard_and_declared_required_env_only(
    tmp_path: Path,
) -> None:
    contract = _agent_s_fixture(tmp_path)
    good_patch = RuntimePlanPatch(
        mode="runtime_plan",
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={"required_environment": {"agent": ["OPENAI_API_KEY", "TEAM_KEY"]}}
        ),
        evidence_paths=("gui_agents/s3/cli_app.py",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Declare OPENAI_API_KEY and supplied TEAM_KEY.",
    )
    repaired = validate_runtime_plan_patch(
        tmp_path,
        contract,
        good_patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        available_secret_aliases=frozenset({"TEAM_KEY"}),
    )
    assert repaired.runtime.required_environment == {
        "agent": ["OPENAI_API_KEY", "TEAM_KEY"]
    }

    bad_patch = good_patch.model_copy(
        update={
            "runtime": contract.runtime.model_copy(
                update={"required_environment": {"agent": ["ARBITRARY_SECRET"]}}
            )
        }
    )
    with pytest.raises(ValueError, match="runtime_repair_readiness_only_setup_allowed"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            bad_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            available_secret_aliases=frozenset({"TEAM_KEY"}),
        )
