from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import (
    authoring_entrypoint,
    bundle_author_v2,
    cli,
    hosted_authoring_entrypoint,
)
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    missing_module_names,
    unexcludable_secret_files,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import BundleAuthorError
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.credentials import (
    ConfigurationAdmission,
    EnvironmentObligation,
    MissingConfigurationError,
    secret_name,
    sensitive_name,
)
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.generated_runtime import (
    GeneratedRuntimeError,
    _copy_sanitized_context,
    _required_context_paths,
)
from fi.alk.harness.hosted_chat_entrypoint import (
    _BUILD_FINISHED,
    _BUILD_PARKED,
    HostedChatRuntime,
)
from fi.alk.harness.input_needed import (
    EXIT_NEEDS_INPUT,
    INPUT_NEEDED_FILE,
    BuildInputRequest,
    asks_for_credential,
    checkpoint_resume_point,
    classify_env_input_kind,
    clear_input_needed,
    is_sensitive_env_name,
    is_user_supplyable_env_name,
    manifest_target_secret_names,
    missing_inputs_from_exception,
    normalize_resume_stage,
    read_input_needed,
    user_inputs_guidance,
    write_input_needed,
)
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.process_preflight import PreflightError
from fi.alk.harness.repair_controller import RepairBudgets, RepairController
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.scenario_tools import write_scenarios


def test_missing_configuration_error_preserves_obligations_and_message() -> None:
    admission = ConfigurationAdmission(
        status="validation_pending",
        missing=[
            EnvironmentObligation(
                process="agent",
                environment_name="STRIPE_API_KEY",
                origin="runtime_declaration",
                source_location="runtime.required_environment.agent",
            ),
            EnvironmentObligation(
                process="agent",
                environment_name="GOOGLE_APPLICATION_CREDENTIALS_JSON",
                origin="compose_required",
                source_location="docker-compose.yml:services.agent.environment",
            ),
            EnvironmentObligation(
                process="worker",
                environment_name="TENANT_REGION",
                origin="runtime_declaration",
                source_location="runtime.required_environment.worker",
            ),
        ],
    )
    with pytest.raises(MissingConfigurationError) as exc_info:
        admission.require_no_missing_declarations()

    assert str(exc_info.value).startswith("target_runtime_configuration_missing: ")
    assert "agent:STRIPE_API_KEY" in str(exc_info.value)

    req = missing_inputs_from_exception(exc_info.value)
    assert req is not None
    assert req.reason_code == "target_runtime_configuration_missing"
    assert req.resume_stage == "validation"
    by_key = {field.key: field for field in req.fields}
    assert set(by_key) == {
        "STRIPE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "TENANT_REGION",
    }
    assert by_key["STRIPE_API_KEY"].kind == "secret"
    assert by_key["STRIPE_API_KEY"].sensitive is True
    assert by_key["GOOGLE_APPLICATION_CREDENTIALS_JSON"].kind == "file"
    assert by_key["GOOGLE_APPLICATION_CREDENTIALS_JSON"].sensitive is True
    assert by_key["TENANT_REGION"].kind == "env_var"
    assert by_key["TENANT_REGION"].sensitive is False
    assert by_key["TENANT_REGION"].process == "worker"


@pytest.mark.parametrize(
    ("exc", "expected_code", "expected_keys"),
    [
        (
            BundleAuthorError(
                "provider_lifecycle_secrets_missing: VAPI_API_KEY, TWILIO_AUTH_TOKEN",
                missing_inputs=("VAPI_API_KEY", "TWILIO_AUTH_TOKEN"),
                reason_code="provider_lifecycle_secrets_missing",
            ),
            "provider_lifecycle_secrets_missing",
            ["VAPI_API_KEY", "TWILIO_AUTH_TOKEN"],
        ),
        (
            BundleAuthorError(
                "provider_import_secret_missing: RETELL_API_KEY",
                missing_inputs=("RETELL_API_KEY",),
                reason_code="provider_import_secret_missing",
            ),
            "provider_import_secret_missing",
            ["RETELL_API_KEY"],
        ),
        (
            RuntimeValidationError(
                "runtime",
                "BundleAuthorError: compose_structural_configuration_missing: BUILD_TOKEN",
            ),
            "compose_structural_configuration_missing",
            ["BUILD_TOKEN"],
        ),
        (
            PreflightError(
                "target_runtime_configuration_missing", "OPENAI_API_KEY, APP_ENV"
            ),
            "target_runtime_configuration_missing",
            ["OPENAI_API_KEY", "APP_ENV"],
        ),
        (
            RuntimeError("provider_import_authoring_secrets_missing"),
            "provider_import_authoring_secrets_missing",
            ["VAPI_API_KEY"],
        ),
    ],
)
def test_missing_inputs_from_exception_deterministic_codes(
    exc: BaseException, expected_code: str, expected_keys: list[str]
) -> None:
    req = missing_inputs_from_exception(exc, default_provider="vapi")
    assert req is not None
    assert req.reason_code == expected_code
    assert [field.key for field in req.fields] == expected_keys


def test_missing_inputs_from_startup_evidence_and_ignores_system_vars() -> None:
    err = RuntimeValidationError("runtime", "process agent exited with code 1")
    err.target_process_evidence = (
        "Traceback:\n  File 'app.py', line 12\n    KeyError: 'PATH'\n"
        "RuntimeError: Missing required environment variable: ACME_API_KEY\n"
    )
    req = missing_inputs_from_exception(err)
    assert req is not None
    assert req.reason_code == "agent_startup_env_missing"
    assert [field.key for field in req.fields] == ["ACME_API_KEY"]

    unrelated = RuntimeValidationError("environment", "syntax error in scenario.json")
    assert missing_inputs_from_exception(unrelated) is None

    # A regular KeyError or ModuleNotFoundError in user code must NOT be misclassified as missing input.
    code_bug = RuntimeValidationError("runtime", "process agent exited with code 1")
    code_bug.target_process_evidence = (
        "Traceback:\n  File '/work/source/app.py', line 44\n"
        "    order = payload['ORDER_ID']\nKeyError: 'ORDER_ID'\n"
    )
    assert missing_inputs_from_exception(code_bug) is None

    # But os.environ['STRIPE_API_KEY'] -> KeyError: 'STRIPE_API_KEY' IS missing input.
    env_key_err = RuntimeValidationError("runtime", "process agent exited with code 1")
    env_key_err.target_process_evidence = (
        "Traceback:\n  File '/work/source/app.py', line 9\n"
        "    key = os.environ['STRIPE_API_KEY']\nKeyError: 'STRIPE_API_KEY'\n"
    )
    req_env = missing_inputs_from_exception(env_key_err)
    assert req_env is not None
    assert [f.key for f in req_env.fields] == ["STRIPE_API_KEY"]


def test_preflight_secret_missing_uses_manifest_candidates() -> None:
    manifest = SimpleNamespace(
        metadata={
            "deferred_agent_settings": ["OPENAI_API_KEY"],
            "provider_lifecycle": {"required_secrets": ["TWILIO_TOKEN"]},
        },
        runtime=SimpleNamespace(
            processes=[
                SimpleNamespace(
                    secrets={
                        "DEEPGRAM_API_KEY": SimpleNamespace(purpose="target_provider"),
                        "SIMULATOR_OPENAI_API_KEY": SimpleNamespace(
                            purpose="simulator_provider"
                        ),
                    }
                )
            ]
        ),
    )
    candidates = manifest_target_secret_names(manifest)
    assert candidates == ["OPENAI_API_KEY", "DEEPGRAM_API_KEY", "TWILIO_TOKEN"]

    req = missing_inputs_from_exception(
        PreflightError("secret_missing", "missing target_provider ref"),
        resume_stage="checks",
        candidate_env_names=candidates,
    )
    assert req is not None
    assert req.resume_stage == "checks"
    assert [f.key for f in req.fields] == candidates


def test_write_read_clear_input_needed_and_user_inputs_guidance(tmp_path: Path) -> None:
    req = BuildInputRequest(
        reason_code="target_runtime_configuration_missing",
        failed_stage="validating_environment",
        resume_stage="validation",
        summary="Missing STRIPE_API_KEY",
        fields=[],
    )
    path = write_input_needed(req, tmp_path)
    assert path == tmp_path / INPUT_NEEDED_FILE
    loaded = read_input_needed(tmp_path)
    assert loaded is not None
    assert loaded.reason_code == "target_runtime_configuration_missing"

    clear_input_needed(tmp_path)
    assert read_input_needed(tmp_path) is None

    guidance = user_inputs_guidance(
        {
            "answers": {
                "clarification": "Use the US billing flow",
                "OPENAI_API_KEY": "sk-should-never-appear",
            },
            "configured_env_names": ["STRIPE_API_KEY", "TENANT_REGION"],
            "configured_file_names": ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
        }
    )
    joined = "\n".join(guidance)
    assert "Use the US billing flow" in joined
    assert "sk-should-never-appear" not in joined
    assert "STRIPE_API_KEY" in joined
    assert "GOOGLE_APPLICATION_CREDENTIALS_JSON" in joined


def test_classify_and_normalize_resume_stage() -> None:
    assert classify_env_input_kind("GOOGLE_APPLICATION_CREDENTIALS_JSON")[0] == "file"
    assert classify_env_input_kind("STRIPE_SECRET_KEY")[0] == "secret"
    assert classify_env_input_kind("DEFAULT_LOCALE")[0] == "env_var"

    assert normalize_resume_stage("reading_agent") == "start"
    assert normalize_resume_stage("building_environment") == "world"
    assert normalize_resume_stage("generating_scenarios") == "scenarios"
    assert normalize_resume_stage("validating_environment") == "validation"
    assert normalize_resume_stage("checks") == "checks"


def test_await_harness_returns_exit_needs_input(tmp_path: Path) -> None:
    req = BuildInputRequest(
        reason_code="build_clarification_needed",
        failed_stage="generating_scenarios",
        resume_stage="scenarios",
        summary="Which region should scenarios test?",
        fields=[],
    )
    write_input_needed(req, tmp_path)
    assert authoring_entrypoint._await_harness(tmp_path) == EXIT_NEEDS_INPUT


def test_hosted_authoring_entrypoint_exits_79_on_missing_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "authoring"
    output.mkdir()
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps({"job_id": "", "run_id": "", "agent": {"connector": "http"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        hosted_authoring_entrypoint, "establish_isolation", lambda: None
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "configure_authoring_credentials",
        lambda: ({}, {}),
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint, "mark_controller_process", lambda: None
    )

    def _raise_missing(*_args, **_kwargs):
        raise RuntimeValidationError(
            "runtime",
            "BundleAuthorError: target_runtime_configuration_missing: agent:OPENAI_API_KEY (runtime.required_environment.agent)",
        )

    monkeypatch.setattr(hosted_authoring_entrypoint, "authoring_main", _raise_missing)
    rc = hosted_authoring_entrypoint.main(
        [str(job_path), "--source", str(tmp_path), "--output", str(output)]
    )
    assert rc == EXIT_NEEDS_INPUT
    marker = read_input_needed(output)
    assert marker is not None
    assert marker.resume_stage == "validation"
    assert [f.key for f in marker.fields] == ["OPENAI_API_KEY"]


def test_hosted_authoring_entrypoint_keeps_exit_78_for_non_input_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "authoring"
    output.mkdir()
    failure_cause = tmp_path / "failure-cause.json"
    job_path = tmp_path / "job.json"
    job_path.write_text(json.dumps({"job_id": "", "run_id": ""}), encoding="utf-8")

    monkeypatch.setattr(
        hosted_authoring_entrypoint, "_FAILURE_CAUSE_PATH", failure_cause
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint, "establish_isolation", lambda: None
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "configure_authoring_credentials",
        lambda: ({}, {}),
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint, "mark_controller_process", lambda: None
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "authoring_main",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeValidationError("environment", "seed SQL syntax error")
        ),
    )

    rc = hosted_authoring_entrypoint.main(
        [str(job_path), "--source", str(tmp_path), "--output", str(output)]
    )
    assert rc == 78
    assert read_input_needed(output) is None


def test_bundle_author_cli_writes_input_needed_and_exits_79(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    source = tmp_path / "src"
    source.mkdir()
    bundle_out = tmp_path / "bundle"
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-1",
                "run_id": "run-1",
                "execution": "local",
                "source": {"kind": "local_repository", "local_path": str(source)},
                "agent": {"connector": "http"},
                "scenario_count": 1,
            }
        ),
        encoding="utf-8",
    )

    def _raise_missing(**_kwargs):
        raise BundleAuthorError(
            "provider_import_secret_missing: VAPI_API_KEY",
            missing_inputs=("VAPI_API_KEY",),
            reason_code="provider_import_secret_missing",
        )

    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", _raise_missing)
    rc = bundle_author_v2.main(
        [
            "--job",
            str(job_path),
            "--source",
            str(source),
            "--authoring",
            str(authoring),
            "--output",
            str(bundle_out),
        ]
    )
    assert rc == EXIT_NEEDS_INPUT
    marker = read_input_needed(authoring)
    assert marker is not None
    assert marker.resume_stage == "checks"
    assert [f.key for f in marker.fields] == ["VAPI_API_KEY"]


def test_authoring_entrypoint_resume_validation_skips_authoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    output = tmp_path / "authoring"
    output.mkdir()
    (output / "contract.json").write_text(
        json.dumps({"modality": "voice", "agent_name": "demo"}), encoding="utf-8"
    )
    (output / FAILURE_FILE).write_text("{}", encoding="utf-8")
    write_input_needed(
        BuildInputRequest(
            reason_code="target_runtime_configuration_missing",
            failed_stage="validating_environment",
            resume_stage="validation",
            summary="stale",
            fields=[],
        ),
        output,
    )
    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {
                "job_id": "job-1",
                "run_id": "run-1",
                "execution": "local",
                "source": {"kind": "local_repository", "local_path": str(source)},
                "agent": {"connector": "http"},
                "scenario_count": 1,
            }
        ),
        encoding="utf-8",
    )

    called = {"await": 0, "auto": 0, "validate": 0, "prove": 0}
    monkeypatch.setattr(
        authoring_entrypoint,
        "_await_harness",
        lambda *_a, **_k: called.__setitem__("await", called["await"] + 1) or 0,
    )

    async def _fake_auto(*_a, **_k):
        called["auto"] += 1
        return 0

    monkeypatch.setattr(authoring_entrypoint, "_auto", _fake_auto)
    monkeypatch.setattr(
        authoring_entrypoint,
        "load_written",
        lambda _out: [SimpleNamespace(scenario_key="s1")],
    )
    monkeypatch.setattr(
        authoring_entrypoint, "_persist_authored_scenario_count", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prove_scenarios",
        lambda *_a, **_k: called.__setitem__("prove", called["prove"] + 1),
    )
    monkeypatch.setattr(
        authoring_entrypoint, "_write_rl_serve_data", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        authoring_entrypoint, "initialize_hosted_compose", lambda *_a, **_k: None
    )

    import fi.alk.harness.authoring_runtime_validation as arv

    async def _fake_validate(*_a, **_k):
        called["validate"] += 1
        return SimpleNamespace(drivable={})

    monkeypatch.setattr(arv, "validate_and_repair", _fake_validate)

    rc = authoring_entrypoint.main(
        [
            str(job_path),
            "--source",
            str(source),
            "--output",
            str(output),
            "--resume-stage",
            "validation",
        ],
        validate_runtime=True,
    )
    assert rc == 0
    assert called["await"] == 0
    assert called["auto"] == 0
    assert called["validate"] == 1
    assert called["prove"] == 1
    assert not (output / FAILURE_FILE).exists()
    assert not (output / INPUT_NEEDED_FILE).exists()


def test_cli_auto_resumes_from_scenarios_on_populated_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    dest = tmp_path / "authoring"
    dest.mkdir()
    (dest / "contract.json").write_text("{}", encoding="utf-8")
    (dest / "manifest.json").write_text("{}", encoding="utf-8")

    ran: list[str] = []

    async def _stub_understand(_args):
        ran.append("understand")
        return 0

    async def _stub_build(_args):
        ran.append("environment")
        return 0

    async def _stub_scenarios(_args):
        ran.append("scenarios")
        return 0

    monkeypatch.setattr(cli, "_understand", _stub_understand)
    monkeypatch.setattr(cli, "_build", _stub_build)
    monkeypatch.setattr(cli, "_scenarios", _stub_scenarios)
    monkeypatch.setattr(
        cli, "load_written", lambda _out: [SimpleNamespace(scenario_key="s1")]
    )

    args = argparse.Namespace(
        path=str(source),
        name="demo",
        kind="repo",
        out=str(dest),
        count=1,
        interactive=False,
        model=None,
        guidance=[],
        authoring_only=True,
        runtime_readiness=None,
        run_model=None,
        resume_stage="scenarios",
    )
    rc = asyncio.run(cli._auto(args))
    assert rc == 0
    assert ran == ["scenarios"]


def test_cli_auto_scenarios_resume_runs_runtime_readiness_and_checks_world_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.mkdir()

    def _run_case(*, with_world: bool, resume_stage: str) -> list[str]:
        dest = tmp_path / f"authoring-{resume_stage}-{with_world}"
        dest.mkdir()
        (dest / "contract.json").write_text(
            AgentContract(agent="demo", modality="chat").model_dump_json(),
            encoding="utf-8",
        )
        if with_world:
            (dest / "manifest.json").write_text("{}", encoding="utf-8")

        ran: list[str] = []

        async def _stub_understand(_args):
            ran.append("understand")
            return 0

        async def _stub_build(_args):
            ran.append("environment")
            return 0

        async def _stub_readiness(_job, _source, _dest):
            ran.append("runtime_readiness")

        async def _stub_scenarios(_args):
            ran.append("scenarios")
            return 0

        monkeypatch.setattr(cli, "_understand", _stub_understand)
        monkeypatch.setattr(cli, "_build", _stub_build)
        monkeypatch.setattr(cli, "_scenarios", _stub_scenarios)
        monkeypatch.setattr(
            cli, "load_written", lambda _out: [SimpleNamespace(scenario_key="s1")]
        )

        job = HarnessJob.model_validate(
            {
                "job_id": "job-1",
                "run_id": "run-1",
                "execution": "local",
                "source": {"kind": "local_repository", "local_path": str(source)},
                "agent": {"connector": "http"},
                "scenario_count": 1,
                "metadata": {"generic_harness_v1": True},
            }
        )
        args = argparse.Namespace(
            path=str(source),
            name="demo",
            kind="repo",
            out=str(dest),
            count=1,
            interactive=False,
            model=None,
            guidance=[],
            authoring_only=True,
            runtime_readiness=_stub_readiness,
            run_model=None,
            job=job,
            resume_stage=resume_stage,
        )
        rc = asyncio.run(cli._auto(args))
        assert rc == 0
        return ran

    # With world saved (manifest.json), scenarios resume starts at runtime_readiness.
    assert _run_case(with_world=True, resume_stage="scenarios") == [
        "runtime_readiness",
        "scenarios",
    ]
    # Without manifest.json, scenarios resume falls back to building the world first.
    assert _run_case(with_world=False, resume_stage="scenarios") == [
        "environment",
        "runtime_readiness",
        "scenarios",
    ]
    # World resume skips understand and starts at environment -> runtime_readiness -> scenarios.
    assert _run_case(with_world=False, resume_stage="world") == [
        "environment",
        "runtime_readiness",
        "scenarios",
    ]


def test_cli_auto_rejects_unsupported_resume_stage_and_missing_contract(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    dest = tmp_path / "authoring"
    dest.mkdir()

    base_args = {
        "path": str(source),
        "name": "demo",
        "kind": "repo",
        "out": str(dest),
        "count": 1,
        "interactive": False,
        "model": None,
        "guidance": [],
        "authoring_only": True,
        "runtime_readiness": None,
        "run_model": None,
    }
    with pytest.raises(ValueError, match="cannot resume"):
        asyncio.run(
            cli._auto(argparse.Namespace(**base_args, resume_stage="validation"))
        )

    with pytest.raises(FileNotFoundError, match="contract.json"):
        asyncio.run(cli._auto(argparse.Namespace(**base_args, resume_stage="world")))


def test_missing_inputs_detects_wrapped_target_runtime_config_and_google_auth() -> None:
    exc = RuntimeError(
        "Generated environment failed real-runtime validation after bounded repair: "
        "BundleAuthorError: target_runtime_configuration_missing: "
        "environment:DEEPGRAM_API_KEY, environment:LIVEKIT_URL, "
        "credential_choice:google_model_auth"
    )
    req = missing_inputs_from_exception(exc)
    assert req is not None
    assert req.reason_code == "target_runtime_configuration_missing"
    keys = [f.key for f in req.fields]
    assert keys == ["DEEPGRAM_API_KEY", "LIVEKIT_URL", "GEMINI_API_KEY"]


def test_missing_inputs_provider_401_vs_403_and_unknown_provider() -> None:
    exc_401 = RuntimeError(
        "ProviderImportError: provider_api_error: GET https://api.retellai.com/v2/agent "
        'returned HTTP 401: {"status":"error","message":"Invalid API Key."}'
    )
    req_retell = missing_inputs_from_exception(exc_401, default_provider="retell")
    assert req_retell is not None
    assert req_retell.reason_code == "provider_credentials_invalid"
    assert [f.key for f in req_retell.fields] == ["RETELL_API_KEY"]

    req_vapi = missing_inputs_from_exception(exc_401, default_provider="vapi")
    assert req_vapi is not None
    assert [f.key for f in req_vapi.fields] == ["VAPI_API_KEY"]

    # Unknown / missing provider must NOT default to RETELL_API_KEY.
    assert missing_inputs_from_exception(exc_401, default_provider=None) is None
    assert missing_inputs_from_exception(exc_401, default_provider="http") is None
    assert (
        missing_inputs_from_exception(
            RuntimeError("provider_import_authoring_secrets_missing"),
            default_provider=None,
        )
        is None
    )

    # HTTP 403 (e.g. Vapi Cloudflare 1010 from sandboxes) must NOT be treated as invalid API key.
    exc_403 = RuntimeError(
        "ProviderImportError: provider_api_error: GET https://api.vapi.ai/assistant/1 "
        "returned HTTP 403: error code: 1010"
    )
    assert missing_inputs_from_exception(exc_403, default_provider="vapi") is None
    assert missing_inputs_from_exception(exc_403, default_provider="retell") is None


def test_sensitivity_rules_and_harness_provided_exclusions() -> None:
    non_secret_names = (
        "MAX_TOKENS",
        "AUTH_MODE",
        "AUTH_METHOD",
        "TOKEN_TYPE",
        "KEY_NAME",
        "KEY_PREFIX",
        "PASS_THRESHOLD",
        "PARTITION_KEY",
        "PRIVATE_MODE",
        "CERT_PATH",
        "OPENAI_BASE_URL",
        "LIVEKIT_URL",
        "WEBHOOK_URL",
        "SERVICE_URI",
        "DEFAULT_LOCALE",
    )
    for name in non_secret_names:
        assert not secret_name(name), name
        assert not sensitive_name(name), name
        assert not is_sensitive_env_name(name), name
        kind, sensitive, _ = classify_env_input_kind(name)
        assert (kind, sensitive) == ("env_var", False), name

    secret_names = (
        "OPENAI_API_KEY",
        "STRIPE_SECRET_KEY",
        "TWILIO_AUTH_TOKEN",
        "BUILD_TOKEN",
        "DB_PASSWORD",
        "SSH_PRIVATE_KEY",
        "AWS_ACCESS_KEY_ID",
        "SIGNING_KEY",
        "SENTRY_DSN",
        "DB_CONNECTION_STRING",
        "SESSION_COOKIE",
        "AUTHORIZATION",
        "STRIPE_SK",
    )
    for name in secret_names:
        assert sensitive_name(name), name
        assert is_sensitive_env_name(name), name
        kind, sensitive, _ = classify_env_input_kind(name)
        assert (kind, sensitive) == ("secret", True), name

    # Harness-provided and OS/runtime vars are never requested from users.
    for excluded in (
        "DATABASE_URL",
        "REDIS_URL",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "TOOLS_API_URL",
        "MCP_URL",
        "PORT",
        "HOST",
        "PATH",
        "HOME",
        "NODE_ENV",
        "SIMULATOR_OPENAI_API_KEY",
        "ALK_FOO",
    ):
        assert not is_user_supplyable_env_name(excluded), excluded

    # Structured obligations filter out harness-provided vars too.
    exc = MissingConfigurationError(
        [
            EnvironmentObligation(
                process="agent",
                environment_name="DATABASE_URL",
                origin="runtime_declaration",
                source_location="runtime.required_environment.agent",
            ),
            EnvironmentObligation(
                process="agent",
                environment_name="REDIS_URL",
                origin="runtime_declaration",
                source_location="runtime.required_environment.agent",
            ),
            EnvironmentObligation(
                process="agent",
                environment_name="STRIPE_API_KEY",
                origin="runtime_declaration",
                source_location="runtime.required_environment.agent",
            ),
        ]
    )
    req = missing_inputs_from_exception(exc)
    assert req is not None
    assert [f.key for f in req.fields] == ["STRIPE_API_KEY"]


def test_secret_material_guard_allows_repair_for_non_required_files_and_blocks_required(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "docs").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "requirements.txt").write_text("httpx\n", encoding="utf-8")
    (source / "tests/test_agent.py").write_text(
        'API_KEY = "sk-unreviewedFixtureValue1234567890"\n', encoding="utf-8"
    )
    (source / "docs/auth.md").write_text(
        "Example: sk-unreviewedFixtureValue1234567890\n", encoding="utf-8"
    )
    required = _required_context_paths(
        source, "requirements.txt", ["python", "agent.py"]
    )

    with pytest.raises(GeneratedRuntimeError) as exc_info:
        _copy_sanitized_context(source, tmp_path / "ctx1", (), required)
    assert unexcludable_secret_files(str(exc_info.value)) == []

    # A flagged tests/ or docs/ file STILL gets a repair round in _validate_and_repair.
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "local",
            "source": {"kind": "local_repository", "local_path": str(source)},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
        }
    )
    calls: list[str] = []

    async def _validate_non_required(*_args):
        calls.append("validate")
        if len(calls) == 1:
            raise RuntimeValidationError("runtime", str(exc_info.value))
        return 1

    async def _repair(phase, _guidance):
        calls.append(f"repair:{phase}")
        (authoring / "repair-marker.txt").write_text("excluded", encoding="utf-8")
        return 0

    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=_validate_non_required,
            repair=_repair,
            controller=RepairController(RepairBudgets(held_case_rounds=0)),
        )
    )
    assert calls == ["validate", "repair:environment", "validate"]

    # When a REQUIRED file (the entrypoint) itself contains a secret, repair cannot exclude it.
    (source / "agent.py").write_text(
        'KEY = "sk-unreviewedFixtureValue1234567890"\n', encoding="utf-8"
    )
    with pytest.raises(GeneratedRuntimeError) as req_exc_info:
        _copy_sanitized_context(source, tmp_path / "ctx2", (), required)
    assert unexcludable_secret_files(str(req_exc_info.value)) == ["agent.py"]

    blocked_calls: list[str] = []

    async def _validate_required(*_args):
        blocked_calls.append("validate")
        raise RuntimeValidationError("runtime", str(req_exc_info.value))

    async def _never_repair(*_args):
        blocked_calls.append("repair")
        return 0

    with pytest.raises(RuntimeValidationError):
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=_validate_required,
                repair=_never_repair,
                controller=RepairController(RepairBudgets(held_case_rounds=0)),
            )
        )
    assert blocked_calls == ["validate"]


def test_missing_module_names_preserves_full_dotted_names_and_allows_progress(
    tmp_path: Path,
) -> None:
    assert missing_module_names(
        "ModuleNotFoundError: No module named 'google.genai'"
    ) == {"google.genai"}
    assert missing_module_names(
        "ModuleNotFoundError: No module named 'google.cloud'"
    ) == {"google.cloud"}
    assert missing_module_names(
        "Error: Cannot find module '@google/genai'\nCannot find module './local'"
    ) == {"@google/genai"}

    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "local",
            "source": {"kind": "local_repository", "local_path": str(source)},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
        }
    )

    attempts = 0
    repairs = 0

    async def _validate_progress(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeValidationError(
                "runtime", "ModuleNotFoundError: No module named 'google.genai'"
            )
        if attempts == 2:
            raise RuntimeValidationError(
                "runtime", "ModuleNotFoundError: No module named 'google.cloud'"
            )
        return 1

    async def _repair(_phase, _guidance):
        nonlocal repairs
        repairs += 1
        (authoring / f"step-{repairs}.txt").write_text("ok", encoding="utf-8")
        return 0

    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=_validate_progress,
            repair=_repair,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=3, environment_patches=3, held_case_rounds=0
                )
            ),
        )
    )
    assert attempts == 3
    assert repairs == 2

    # Repeating the exact same missing dotted module stops repair immediately.
    repeat_repairs = 0

    async def _validate_repeat(*_args):
        raise RuntimeValidationError(
            "runtime", "ModuleNotFoundError: No module named 'google.genai'"
        )

    async def _count_repair(_phase, _guidance):
        nonlocal repeat_repairs
        repeat_repairs += 1
        (authoring / f"repeat-{repeat_repairs}.txt").write_text("x", encoding="utf-8")
        return 0

    with pytest.raises(RuntimeValidationError):
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=_validate_repeat,
                repair=_count_repair,
                controller=RepairController(
                    RepairBudgets(
                        runtime_patches=3, environment_patches=3, held_case_rounds=0
                    )
                ),
            )
        )
    assert repeat_repairs == 1


@pytest.mark.parametrize("generic", [True, False])
def test_validate_and_repair_reraises_input_request_without_repair(
    tmp_path: Path, generic: bool
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "local",
            "source": {"kind": "local_repository", "local_path": str(source)},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": generic},
        }
    )
    request = BuildInputRequest(
        reason_code="target_runtime_configuration_missing",
        failed_stage="validating_environment",
        resume_stage="validation",
        summary="Missing OPENAI_API_KEY",
        fields=[],
    )
    repaired = 0

    async def _validate(*_args):
        raise RuntimeValidationError("runtime", "missing key", input_request=request)

    async def _repair(*_args):
        nonlocal repaired
        repaired += 1
        return 0

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                job, source, authoring, validate=_validate, repair=_repair
            )
        )
    assert exc_info.value.input_request is request
    assert repaired == 0


def test_park_build_interrupts_turn_and_refuses_credential_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_agent_sdk.types import PermissionResultDeny

    workspace = tmp_path / "authoring"
    workspace.mkdir()
    (workspace / "contract.json").write_text(
        AgentContract(agent="demo", modality="chat").model_dump_json(),
        encoding="utf-8",
    )
    (workspace / "manifest.json").write_text("{}", encoding="utf-8")

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = workspace
    runtime.backend_name = "claude"
    runtime._from_platform = True
    runtime.client = SimpleNamespace(turn_context={})
    runtime._designing = lambda: False  # type: ignore[method-assign]
    runtime._build_interactive_input_enabled = lambda: True  # type: ignore[method-assign]
    checkpoints = 0

    async def _fake_checkpoint():
        nonlocal checkpoints
        checkpoints += 1
        return {}

    runtime._checkpoint = _fake_checkpoint  # type: ignore[method-assign]

    # Credential questions are refused before emitting or parking (plaintext clarification must never carry secrets).
    monkeypatch.setenv("ALK_BUILD_INTERACTIVE_INPUT", "1")
    assert asks_for_credential("Please paste your OPENAI_API_KEY")
    assert asks_for_credential("What is the database password?")
    assert not asks_for_credential("Which region should scenarios test?")
    assert not asks_for_credential("Should MAX_TOKENS be 512 or 1024?")

    refusal = asyncio.run(
        runtime._ask(
            "AskUserQuestion",
            {"questions": [{"question": "Please enter your OPENAI_API_KEY"}]},
            None,
        )
    )
    assert isinstance(refusal, PermissionResultDeny)
    assert "credential is never asked" in refusal.message.lower()
    assert read_input_needed(workspace) is None
    assert not (workspace / _BUILD_FINISHED).exists()

    direct_refusal = asyncio.run(
        runtime._park_build(
            "What is the database password?",
            [],
            [{"question": "What is the database password?"}],
        )
    )
    assert isinstance(direct_refusal, PermissionResultDeny)
    assert read_input_needed(workspace) is None
    assert not (workspace / _BUILD_FINISHED).exists()

    # Normal clarifying question checkpoints, writes marker + finished file, and interrupts the Claude turn.
    parked = asyncio.run(
        runtime._park_build(
            "Which billing region should scenarios test?",
            ["US", "EU"],
            [{"question": "Which billing region should scenarios test?"}],
        )
    )
    assert checkpoints == 1
    assert isinstance(parked, PermissionResultDeny)
    assert parked.interrupt is True
    assert parked.message == _BUILD_PARKED
    finished = json.loads((workspace / _BUILD_FINISHED).read_text(encoding="utf-8"))
    assert finished == {
        "status": "waiting",
        "reason_code": "build_clarification_needed",
    }
    marker = read_input_needed(workspace)
    assert marker is not None
    assert marker.resume_stage == "scenarios"
    assert marker.failed_stage == "generating_scenarios"
    assert marker.fields[0].kind == "choice"
    assert [opt.value for opt in marker.fields[0].options] == ["US", "EU"]


def test_validation_resume_chat_contract_real_load_written_full_skip_and_short_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.alk.harness.authoring_runtime_validation as arv

    def _run_validation_resume(
        *,
        case_name: str,
        scenario_count: int,
        written_names: list[str],
        with_manifest: bool = True,
        supported_cases: int | None = None,
    ) -> dict[str, object]:
        case_dir = tmp_path / case_name
        source = case_dir / "src"
        source.mkdir(parents=True)
        output = case_dir / "authoring"
        output.mkdir()
        (output / "contract.json").write_text(
            AgentContract(agent="demo", modality="chat").model_dump_json(),
            encoding="utf-8",
        )
        if with_manifest:
            (output / "manifest.json").write_text("{}", encoding="utf-8")
        if written_names:
            write_scenarios(
                [
                    Scenario(name=name, instruction=f"Handle {name}")
                    for name in written_names
                ],
                output,
            )
        if supported_cases is not None:
            yield_path = output / "generic-harness" / "yield.json"
            yield_path.parent.mkdir(parents=True, exist_ok=True)
            yield_path.write_text(
                json.dumps({"supports": {"cases": supported_cases}}),
                encoding="utf-8",
            )
        job_path = case_dir / "job.json"
        job_path.write_text(
            json.dumps(
                {
                    "job_id": "job-1",
                    "run_id": "run-1",
                    "execution": "local",
                    "source": {"kind": "local_repository", "local_path": str(source)},
                    "agent": {"connector": "http"},
                    "scenario_count": scenario_count,
                    "metadata": {"generic_harness_v1": True},
                }
            ),
            encoding="utf-8",
        )

        auto_resume_stages: list[str | None] = []
        validate_calls: list[bool] = []
        proved = 0

        def _record_prove() -> None:
            nonlocal proved
            proved += 1

        async def _fake_auto(ns):
            auto_resume_stages.append(ns.resume_stage)
            # Simulate authoring finishing the missing scenarios so post-authoring succeeds.
            write_scenarios(
                [
                    Scenario(name=f"case-{idx}", instruction=f"Handle {idx}")
                    for idx in range(scenario_count)
                ],
                output,
            )
            return 0

        async def _fake_validate(*_args, readiness_only: bool = False, **_kwargs):
            validate_calls.append(readiness_only)
            return SimpleNamespace(drivable={})

        monkeypatch.setattr(authoring_entrypoint, "_auto", _fake_auto)
        monkeypatch.setattr(
            authoring_entrypoint, "initialize_hosted_compose", lambda *_a, **_k: None
        )
        monkeypatch.setattr(
            authoring_entrypoint,
            "_prove_scenarios",
            lambda *_a, **_k: _record_prove(),
        )
        monkeypatch.setattr(
            authoring_entrypoint, "_write_rl_serve_data", lambda *_a, **_k: None
        )
        monkeypatch.setattr(arv, "validate_and_repair", _fake_validate)

        rc = authoring_entrypoint.main(
            [
                str(job_path),
                "--source",
                str(source),
                "--output",
                str(output),
                "--resume-stage",
                "validation",
            ],
            validate_runtime=True,
        )
        return {
            "rc": rc,
            "auto_resume_stages": auto_resume_stages,
            "validate_calls": validate_calls,
            "proved": proved,
            "persisted_count": json.loads(job_path.read_text(encoding="utf-8"))[
                "scenario_count"
            ],
        }

    # Full suite on disk: skips _auto, runs chat runtime_readiness (readiness_only=True) then full validation.
    full = _run_validation_resume(
        case_name="full-suite",
        scenario_count=2,
        written_names=["case-one", "case-two"],
    )
    assert full["rc"] == 0
    assert full["auto_resume_stages"] == []
    assert full["validate_calls"] == [True, False]
    assert full["proved"] == 1
    assert full["persisted_count"] == 2

    # Short suite (1 of 3 written) with saved world: falls back to _auto(resume_stage="scenarios").
    short = _run_validation_resume(
        case_name="short-suite",
        scenario_count=3,
        written_names=["case-one"],
        with_manifest=True,
    )
    assert short["rc"] == 0
    assert short["auto_resume_stages"] == ["scenarios"]
    assert short["validate_calls"] == [False]
    assert short["persisted_count"] == 3

    # Short suite without saved world: falls back to _auto(resume_stage="world").
    no_world = _run_validation_resume(
        case_name="short-no-world",
        scenario_count=2,
        written_names=["case-one"],
        with_manifest=False,
    )
    assert no_world["rc"] == 0
    assert no_world["auto_resume_stages"] == ["world"]

    # Respects supported_count when yield.json caps the achievable suite size.
    capped = _run_validation_resume(
        case_name="supported-cap",
        scenario_count=5,
        written_names=["case-one", "case-two"],
        supported_cases=2,
    )
    assert capped["rc"] == 0
    assert capped["auto_resume_stages"] == []
    assert capped["validate_calls"] == [True, False]


def test_hosted_authoring_entrypoint_broad_except_derives_stage_and_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "authoring"
    output.mkdir()
    assert checkpoint_resume_point(output) == ("start", "reading_agent")
    (output / "contract.json").write_text(
        AgentContract(agent="demo", modality="voice").model_dump_json(),
        encoding="utf-8",
    )
    assert checkpoint_resume_point(output) == ("world", "building_environment")
    (output / "manifest.json").write_text("{}", encoding="utf-8")
    assert checkpoint_resume_point(output) == ("scenarios", "generating_scenarios")

    job_path = tmp_path / "job.json"
    job_path.write_text(
        json.dumps(
            {"job_id": "j1", "run_id": "r1", "agent": {"connector": "retell_chat"}}
        ),
        encoding="utf-8",
    )
    assert hosted_authoring_entrypoint._authoring_job_context([str(job_path)]) == (
        "j1",
        "r1",
        {},
        "retell",
    )

    monkeypatch.setattr(
        hosted_authoring_entrypoint, "establish_isolation", lambda: None
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "configure_authoring_credentials",
        lambda: ({}, {}),
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint, "mark_controller_process", lambda: None
    )
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "authoring_main",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("provider_api_error: GET /v2/agent returned HTTP 401")
        ),
    )

    rc = hosted_authoring_entrypoint.main(
        [str(job_path), "--source", str(tmp_path), "--output", str(output)]
    )
    assert rc == EXIT_NEEDS_INPUT
    marker = read_input_needed(output)
    assert marker is not None
    assert marker.reason_code == "provider_credentials_invalid"
    assert marker.resume_stage == "scenarios"
    assert marker.failed_stage == "generating_scenarios"
    assert [f.key for f in marker.fields] == ["RETELL_API_KEY"]


def test_google_generative_ai_api_key_has_known_env_label() -> None:
    from fi.alk.harness.input_needed import _KNOWN_ENV_LABELS

    assert _KNOWN_ENV_LABELS["GOOGLE_GENERATIVE_AI_API_KEY"] == (
        "Google Generative AI API key"
    )
