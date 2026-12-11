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
from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.bundle_author_v2 import BundleAuthorError
from fi.alk.harness.credentials import (
    ConfigurationAdmission,
    EnvironmentObligation,
    MissingConfigurationError,
)
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.input_needed import (
    EXIT_NEEDS_INPUT,
    INPUT_NEEDED_FILE,
    BuildInputRequest,
    classify_env_input_kind,
    clear_input_needed,
    manifest_target_secret_names,
    missing_inputs_from_exception,
    normalize_resume_stage,
    read_input_needed,
    user_inputs_guidance,
    write_input_needed,
)
from fi.alk.harness.process_preflight import PreflightError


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
            PreflightError("target_runtime_configuration_missing", "OPENAI_API_KEY, APP_ENV"),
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

    monkeypatch.setattr(hosted_authoring_entrypoint, "establish_isolation", lambda: None)
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "configure_authoring_credentials",
        lambda: ({}, {}),
    )
    monkeypatch.setattr(hosted_authoring_entrypoint, "mark_controller_process", lambda: None)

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

    monkeypatch.setattr(hosted_authoring_entrypoint, "_FAILURE_CAUSE_PATH", failure_cause)
    monkeypatch.setattr(hosted_authoring_entrypoint, "establish_isolation", lambda: None)
    monkeypatch.setattr(
        hosted_authoring_entrypoint,
        "configure_authoring_credentials",
        lambda: ({}, {}),
    )
    monkeypatch.setattr(hosted_authoring_entrypoint, "mark_controller_process", lambda: None)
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
    monkeypatch.setattr(authoring_entrypoint, "load_written", lambda _out: [SimpleNamespace(scenario_key="s1")])
    monkeypatch.setattr(authoring_entrypoint, "_persist_authored_scenario_count", lambda *_a, **_k: None)
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prove_scenarios",
        lambda *_a, **_k: called.__setitem__("prove", called["prove"] + 1),
    )
    monkeypatch.setattr(authoring_entrypoint, "_write_rl_serve_data", lambda *_a, **_k: None)
    monkeypatch.setattr(authoring_entrypoint, "initialize_hosted_compose", lambda *_a, **_k: None)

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
    monkeypatch.setattr(cli, "load_written", lambda _out: [SimpleNamespace(scenario_key="s1")])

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


def test_missing_inputs_detects_provider_api_401_error() -> None:
    exc = RuntimeError(
        'ProviderImportError: provider_api_error: GET https://api.retellai.com/v2/agent '
        'returned HTTP 401: {"status":"error","message":"Invalid API Key."}'
    )
    req = missing_inputs_from_exception(exc, default_provider="retell")
    assert req is not None
    assert req.reason_code == "provider_credentials_invalid"
    assert [f.key for f in req.fields] == ["RETELL_API_KEY"]
