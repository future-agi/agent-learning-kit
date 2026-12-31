import asyncio
import json
from types import SimpleNamespace

import pytest

from fi.alk.harness import authoring_entrypoint, cli, local_certified_runtime
from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.job import HarnessJob, HarnessStage


def job_for(source):
    return HarnessJob(
        job_id="early-readiness",
        run_id="early-readiness",
        execution="local",
        source={"kind": "local_repository", "local_path": str(source)},
        agent={"connector": "auto"},
        scenario_count=2,
        metadata={"generic_harness_v1": True},
    )


@pytest.mark.parametrize("fails", [False, True])
def test_real_readiness_gates_public_generation(tmp_path, monkeypatch, fails):
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    job = job_for(source)
    observed = []

    async def understand(args):
        observed.append("understand")
        (output / "contract.json").write_text(
            json.dumps({"agent": "example", "modality": "chat"})
        )
        return 0

    async def build(args):
        observed.append("build")
        return 0

    async def readiness(candidate, candidate_source, candidate_authoring):
        observed.append("internal-chat")
        assert candidate.scenario_count == 2
        assert candidate_source == source
        assert candidate_authoring == output
        assert not (output / "scenarios").exists()
        if fails:
            raise RuntimeValidationError("environment", "chat failed")

    async def scenarios(args):
        observed.append("public-scenarios")
        assert args.count == 2
        return 0

    monkeypatch.setattr(cli, "_understand", understand)
    monkeypatch.setattr(cli, "_build", build)
    monkeypatch.setattr(cli, "_scenarios", scenarios)
    monkeypatch.setattr(cli, "load_written", lambda _: [object(), object()])
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)
    args = SimpleNamespace(
        path=str(source),
        out=str(output),
        name="example",
        kind="repo",
        count=2,
        model=None,
        authoring_only=True,
        job=job,
        runtime_readiness=readiness,
    )
    if fails:
        with pytest.raises(RuntimeValidationError, match="chat failed"):
            asyncio.run(cli._auto(args))
        assert observed == ["understand", "build", "internal-chat"]
    else:
        assert asyncio.run(cli._auto(args)) == 0
        assert observed == ["understand", "build", "internal-chat", "public-scenarios"]
    assert job.scenario_count == 2
    assert not (output / "runtime-validation.json").exists()


@pytest.mark.parametrize("runtime_enabled", [False, True])
def test_hosted_execution_capability_controls_early_gate(
    tmp_path, monkeypatch, runtime_enabled
):
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    job = job_for(source)
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json())
    observed = []

    async def validate(candidate, candidate_source, candidate_authoring, **kwargs):
        observed.append("readiness" if kwargs.get("readiness_only") else "final")
        assert candidate.scenario_count == 2

    async def auto(args):
        output.mkdir()
        if runtime_enabled:
            await args.runtime_readiness(job, source, output)
        else:
            assert args.runtime_readiness is None
        observed.append("public-scenarios")
        return 0

    monkeypatch.setattr(authoring_entrypoint, "_auto", auto)
    monkeypatch.setattr(
        authoring_entrypoint, "load_written", lambda _: [object(), object()]
    )
    monkeypatch.setattr(
        "fi.alk.harness.authoring_runtime_validation.validate_and_repair", validate
    )
    assert (
        authoring_entrypoint.main(
            [str(job_path), "--source", str(source), "--output", str(output)],
            validate_runtime=runtime_enabled,
        )
        == 0
    )
    assert observed == (
        ["readiness", "public-scenarios", "final"]
        if runtime_enabled
        else ["public-scenarios"]
    )


def test_local_readiness_uses_private_scoped_credential_handoff(tmp_path, monkeypatch):
    job = job_for(tmp_path)
    secrets_path = None

    async def once(candidate, source, authoring, **kwargs):
        nonlocal secrets_path
        secrets_path = kwargs["secrets_path"]
        assert kwargs["local_runtime"] is True
        assert kwargs["readiness_only"] is True
        assert secrets_path.stat().st_mode & 0o777 == 0o600
        assert json.loads(secrets_path.read_text()) == {"TARGET": "private-value"}
        return 0

    async def repair(candidate, source, authoring, **kwargs):
        assert kwargs["readiness_only"] is True
        await kwargs["validate"](candidate, source, authoring)

    monkeypatch.delenv("ALK_SANDBOX_UPLOAD_ROOT", raising=False)
    monkeypatch.setattr(
        local_certified_runtime,
        "_runtime_values",
        lambda _: {"TARGET": "private-value"},
    )
    monkeypatch.setattr(local_certified_runtime, "validate_once", once)
    monkeypatch.setattr(local_certified_runtime, "validate_and_repair", repair)
    asyncio.run(
        local_certified_runtime.check_local_runtime_readiness(
            job, tmp_path, tmp_path / "output"
        )
    )
    assert secrets_path is not None and not secrets_path.exists()


def test_executor_reports_early_failure_without_running_suite(tmp_path, monkeypatch):
    from fi.alk.harness.executor import HarnessExecutor

    async def auto(args):
        assert (
            args.runtime_readiness
            is local_certified_runtime.check_local_runtime_readiness
        )
        raise RuntimeValidationError("runtime", "installation failed")

    async def unexpected(*args, **kwargs):
        pytest.fail("suite execution must not run after failed early readiness")

    monkeypatch.setattr(cli, "_auto", auto)
    monkeypatch.setattr(local_certified_runtime, "run_local_certified", unexpected)
    result = asyncio.run(
        HarnessExecutor().run(
            job_for(tmp_path), source=tmp_path, output=tmp_path / "output"
        )
    )
    assert result.stage is HarnessStage.FAILED
    assert result.completed_scenarios == 0
    assert result.failure.code == "generic_runtime_validation_failed"


def _setup_await_harness_build(
    tmp_path,
    monkeypatch,
    *,
    contract_body: str | None,
    source_kind: str = "local_repository",
    validate,
    prove=None,
):
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    output.mkdir()
    if contract_body is not None:
        (output / "contract.json").write_text(contract_body)
    (output / "_FINISHED").write_text("ok\n")
    source_spec = (
        {"kind": "provider"}
        if source_kind == "provider"
        else {"kind": "local_repository", "local_path": str(source)}
    )
    job = HarnessJob(
        job_id="await-readiness",
        run_id="await-readiness",
        execution="local",
        source=source_spec,
        agent={"connector": "auto"},
        scenario_count=2,
        metadata={"generic_harness_v1": True},
    )
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json())

    monkeypatch.setattr(authoring_entrypoint, "_await_harness", lambda _: 0)
    monkeypatch.setattr(authoring_entrypoint, "_review_while_writing", lambda *a, **kw: None)
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prove_scenarios",
        prove if prove is not None else (lambda *a, **kw: None),
    )
    monkeypatch.setattr(
        authoring_entrypoint, "load_written", lambda _: [object(), object()]
    )
    monkeypatch.setattr(
        "fi.alk.harness.authoring_runtime_validation.validate_and_repair", validate
    )
    return [
        str(job_path),
        "--source",
        str(source),
        "--output",
        str(output),
        "--await-harness",
    ]


@pytest.mark.parametrize(
    ("contract_body", "source_kind", "expected"),
    [
        (json.dumps({"agent": "example", "modality": "chat"}), "local_repository", ["readiness", "final"]),
        (json.dumps({"agent": "example", "modality": "voice"}), "local_repository", ["final"]),
        (json.dumps({"agent": "example", "modality": "chat"}), "provider", ["final"]),
        (None, "local_repository", ["final"]),
        ("{", "local_repository", ["final"]),
    ],
)
def test_await_harness_runs_readiness_before_final_validation(
    tmp_path, monkeypatch, contract_body, source_kind, expected
):
    observed = []

    async def validate(candidate, candidate_source, candidate_authoring, **kwargs):
        observed.append("readiness" if kwargs.get("readiness_only") else "final")

    argv = _setup_await_harness_build(
        tmp_path,
        monkeypatch,
        contract_body=contract_body,
        source_kind=source_kind,
        validate=validate,
    )
    assert authoring_entrypoint.main(argv, validate_runtime=True) == 0
    assert observed == expected


def test_await_harness_readiness_failure_stops_before_final_validation(
    tmp_path, monkeypatch
):
    observed = []

    async def validate(candidate, candidate_source, candidate_authoring, **kwargs):
        if kwargs.get("readiness_only"):
            observed.append("readiness")
            raise RuntimeValidationError("environment", "bad chat template")
        observed.append("final")

    def unexpected_prove(*args, **kwargs):
        observed.append("prove")

    argv = _setup_await_harness_build(
        tmp_path,
        monkeypatch,
        contract_body=json.dumps({"agent": "example", "modality": "chat"}),
        validate=validate,
        prove=unexpected_prove,
    )
    with pytest.raises(RuntimeValidationError, match="bad chat template"):
        authoring_entrypoint.main(argv, validate_runtime=True)
    assert observed == ["readiness"]


def test_early_readiness_unsupported_chat_ingress_emits_exit_78_and_propagates_cause(
    tmp_path, monkeypatch
):
    from fi.alk.harness.job import FailureCause

    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    job = job_for(source)
    observed = []

    async def understand(args):
        observed.append("understand")
        (output / "contract.json").write_text(
            json.dumps({"agent": "example", "modality": "chat"}), encoding="utf-8"
        )
        return 0

    async def build(args):
        observed.append("build")
        return 0

    async def readiness(candidate, candidate_source, candidate_authoring):
        observed.append("internal-chat")
        raise RuntimeValidationError(
            "environment",
            "unsupported_chat_ingress: Interactive console REPL detected in repl.py",
            cause=FailureCause.CHAT_INGRESS_UNSUPPORTED,
        )

    async def scenarios(args):
        observed.append("public-scenarios")
        return 0

    monkeypatch.setattr(cli, "_understand", understand)
    monkeypatch.setattr(cli, "_build", build)
    monkeypatch.setattr(cli, "_scenarios", scenarios)
    monkeypatch.setattr(cli, "load_written", lambda _: [object(), object()])
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)
    args = SimpleNamespace(
        path=str(source),
        out=str(output),
        name="example",
        kind="repo",
        count=2,
        model=None,
        authoring_only=True,
        job=job,
        runtime_readiness=readiness,
    )

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(cli._auto(args))

    assert exc_info.value.cause is FailureCause.CHAT_INGRESS_UNSUPPORTED
    assert observed == ["understand", "build", "internal-chat"]
    events = [
        json.loads(line)
        for line in (output / "harness-events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    failed_events = [
        event for event in events if event.get("type") == "harness.stage.failed"
    ]
    assert len(failed_events) == 1
    assert failed_events[0]["payload"]["status"] == 78
    assert failed_events[0]["payload"]["code"] == "unsupported_chat_ingress"


def test_review_while_writing_stops_hosted_build_on_unrepairable_readiness_failure(
    tmp_path, monkeypatch
):
    import threading

    from fi.alk.harness import authoring_runtime_validation as validation
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.failure_file import FAILURE_FILE

    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "authoring"
    output.mkdir()
    (output / "manifest.json").write_text("{}", encoding="utf-8")
    (output / "contract.json").write_text(
        json.dumps(
            {
                "agent": "example",
                "modality": "chat",
                "tools": [{"name": "lookup"}],
                "data_store": {"kind": "postgres"},
            }
        ),
        encoding="utf-8",
    )
    job = job_for(source)
    probed_flags: list[bool] = []

    async def failing_probe(candidate_job, candidate_source, staging, review=None):
        probed_flags.append(bool(getattr(review, "_probe_readiness", False)))
        raise RuntimeValidationError(
            "runtime",
            "Target agent returned HTTP 401 Unauthorized",
            diagnostics=(
                HarnessDiagnostic.create(
                    stage=HarnessStage.CONNECTING_AGENT,
                    component="chat_ingress",
                    code="cua_endpoint_auth_failed",
                    message="Target agent returned HTTP 401 Unauthorized",
                ),
            ),
        )

    monkeypatch.setattr(validation, "validate_once", failing_probe)
    monkeypatch.setattr(authoring_entrypoint.time, "sleep", lambda _s: None)
    done = threading.Event()
    authoring_entrypoint._review_while_writing(job, source, output, done)

    assert probed_flags == [True]
    failure_path = output / FAILURE_FILE
    assert failure_path.is_file()
    failure = json.loads(failure_path.read_text(encoding="utf-8"))
    assert failure["code"] == "cua_endpoint_auth_failed"
    assert "401 Unauthorized" in failure["message"]
    assert (
        authoring_entrypoint._await_harness(output)
        == authoring_entrypoint.EXIT_REFUSED
    )


def test_review_while_writing_defers_repairable_failure_to_final_validation(
    tmp_path, monkeypatch
):
    import threading

    from fi.alk.harness import authoring_runtime_validation as validation
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.failure_file import FAILURE_FILE

    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "authoring"
    output.mkdir()
    (output / "manifest.json").write_text("{}", encoding="utf-8")
    (output / "contract.json").write_text(
        json.dumps(
            {
                "agent": "example",
                "modality": "chat",
                "tools": [{"name": "lookup"}],
                "data_store": {"kind": "postgres"},
            }
        ),
        encoding="utf-8",
    )
    job = job_for(source)
    calls = 0

    async def repairable_failure(candidate_job, candidate_source, staging, review=None):
        nonlocal calls
        calls += 1
        if calls >= 2:
            done.set()
        raise RuntimeValidationError(
            "environment",
            "world import failed transiently",
            diagnostics=(
                HarnessDiagnostic.create(
                    stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    component="world_import",
                    code="world_import_runtime_error",
                    message="world import failed transiently",
                ),
            ),
        )

    monkeypatch.setattr(validation, "validate_once", repairable_failure)
    monkeypatch.setattr(authoring_entrypoint.time, "sleep", lambda _s: None)
    done = threading.Event()
    authoring_entrypoint._review_while_writing(job, source, output, done)

    assert calls >= 1
    assert not (output / FAILURE_FILE).is_file()
