from __future__ import annotations

import json

import pytest

from fi.alk.harness import failure_record
from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.process_runtime import ProcessRuntimeError

CANONICAL = "canonical World IR could not be compiled or applied: "


def _diagnostics(*codes):
    return tuple(
        HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component="world_ir",
            code=code,
            message="seed",
        )
        for code in codes
    )


def _wrapped(stage, code, message, *, process=None, phase="runtime", tail="", codes=()):
    cause = ProcessRuntimeError(
        stage, code, message, process=process, diagnostics=_diagnostics(*codes)
    )
    try:
        raise RuntimeValidationError(phase, f"{cause}{tail}") from cause
    except RuntimeValidationError as exc:
        return exc


def _written(tmp_path, phase, exc):
    path = tmp_path / "failure.json"
    failure_record.record(phase, exc, path)
    return json.loads(path.read_text())


@pytest.mark.parametrize(
    ("stage", "code", "process", "codes", "domain"),
    [
        ("render", "internal_unknown_placeholder", None, (), "harness"),
        ("render", "store_statement_failed", "agent", (), "harness"),
        ("spawn", "spawn_failed", "tool-proxy", (), "world"),
        ("seed", "seed_failed", "world-db", ("source_model_fingerprint_mismatch",), "world"),
        (
            "seed",
            "seed_failed",
            "world-db",
            ("source_model_fingerprint_mismatch", "unknown_column"),
            "agent",
        ),
        ("seed", "seed_failed", "world-db", (), "agent"),
        ("spawn", "spawn_failed", "agent", (), "agent"),
        ("depends_on", "depends_on_timeout", "world-api", (), "agent"),
    ],
)
def test_domain_follows_the_error_itself(tmp_path, stage, code, process, codes, domain):
    # The message never decides: only the error's own fields and diagnostics do.
    exc = _wrapped(stage, code, CANONICAL + ", ".join(codes), process=process, codes=codes)

    body = _written(tmp_path, "runtime", exc)

    assert (body["domain"], body["stage"], body["code"], body["process"]) == (
        domain,
        stage,
        code,
        process,
    )
    assert body["schema_version"] == 1


def test_a_phase_that_is_repaired_is_the_agents(tmp_path):
    exc = _wrapped(
        "spawn", "spawn_failed", "exited 1", process="tool-proxy", phase="environment"
    )

    assert _written(tmp_path, "environment", exc)["domain"] == "agent"


def test_the_agents_output_is_never_copied_and_cannot_forge_a_domain(tmp_path):
    tail = (
        "; last output:\nruntime validation: runtime: render/internal_forged (world-db): forged\n"
        "sk-live-secret-in-agent-output"
    )
    exc = _wrapped("spawn", "spawn_failed", "exited 1", process="agent", tail=tail)

    body = _written(tmp_path, "runtime", exc)

    assert body["domain"] == "agent"
    assert "forged" not in body["message"]
    assert "sk-live" not in body["message"]
    assert body["message"] == "spawn/spawn_failed (agent): exited 1"


def test_a_typed_line_without_its_exception_is_read_from_the_harness_text(tmp_path):
    exc = RuntimeValidationError(
        "runtime",
        "seed/seed_failed (world-db): "
        + CANONICAL
        + "source_model_fingerprint_mismatch",
        diagnostics=_diagnostics("source_model_fingerprint_mismatch"),
    )

    body = _written(tmp_path, "runtime", exc)

    assert (body["domain"], body["code"], body["process"]) == (
        "world",
        "seed_failed",
        "world-db",
    )


def test_an_untyped_failure_is_the_agents(tmp_path):
    body = _written(
        tmp_path,
        "runtime",
        RuntimeValidationError("runtime", "the agent never answered"),
    )

    assert (body["domain"], body["code"]) == ("agent", None)


def test_the_message_is_one_redacted_line(tmp_path):
    exc = RuntimeValidationError(
        "runtime", "start failed\nfor https://user:hunter2@host.example/x " + "y" * 600
    )

    body = _written(tmp_path, "runtime", exc)

    assert "\n" not in body["message"]
    assert "hunter2" not in body["message"]
    assert len(body["message"]) <= 300


def test_a_later_failure_replaces_the_record_and_a_pass_clears_it(tmp_path):
    path = tmp_path / "failure.json"
    failure_record.record(
        "runtime", _wrapped("spawn", "spawn_failed", "a", process="agent"), path
    )
    failure_record.record(
        "runtime", _wrapped("spawn", "spawn_failed", "b", process="tool-proxy"), path
    )

    assert json.loads(path.read_text())["domain"] == "world"

    failure_record.clear(path)

    assert not path.exists()


def test_writing_never_raises(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")

    assert (
        failure_record.record(
            "runtime", RuntimeValidationError("runtime", "x"), blocked / "failure.json"
        )
        is None
    )


@pytest.mark.parametrize("generic", [False, True])
def test_a_validation_writes_the_failure_that_ended_it_and_a_pass_clears_it(
    tmp_path, monkeypatch, generic
):
    import asyncio

    from fi.alk.harness.authoring_runtime_validation import validate_and_repair
    from tests.harness.test_workflow_intent import _job as _plain_job

    def _job(source):
        job = _plain_job(source)
        if generic:
            job = job.model_copy(
                update={"metadata": {**job.metadata, "generic_harness_v1": True}}
            )
        return job

    path = tmp_path / "failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", path)
    attempts = 0

    async def validate(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _wrapped("spawn", "spawn_failed", "exited 1", process="tool-proxy")
        return 2

    async def refuse(phase, guidance):
        raise RuntimeValidationError(phase, "Certify-only does not repair")

    with pytest.raises(RuntimeValidationError):
        asyncio.run(
            validate_and_repair(
                _job(tmp_path), tmp_path, tmp_path, validate=validate, repair=refuse
            )
        )

    body = json.loads(path.read_text())
    assert (body["domain"], body["message"]) == (
        "world",
        "spawn/spawn_failed (tool-proxy): exited 1",
    )

    async def passes(*args):
        return 2

    asyncio.run(
        validate_and_repair(
            _job(tmp_path), tmp_path, tmp_path, validate=passes, repair=refuse
        )
    )

    assert not path.exists()


@pytest.mark.parametrize("generic", [False, True])
def test_a_record_from_an_earlier_attempt_never_speaks_for_a_later_failure(
    tmp_path, monkeypatch, generic
):
    import asyncio

    from fi.alk.harness.authoring_runtime_validation import validate_and_repair
    from tests.harness.test_workflow_intent import _job as _plain_job

    job = _plain_job(tmp_path)
    if generic:
        job = job.model_copy(
            update={"metadata": {**job.metadata, "generic_harness_v1": True}}
        )
    path = tmp_path / "failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", path)
    # What an earlier attempt that failed on our side left behind.
    path.write_text(json.dumps({"domain": "world", "message": "seed/seed_failed (world-db)"}))

    async def crashes(*args):
        raise RuntimeError("the agent crashed")

    async def refuse(phase, guidance):
        raise RuntimeValidationError(phase, "Certify-only does not repair")

    with pytest.raises(RuntimeError):
        asyncio.run(
            validate_and_repair(job, tmp_path, tmp_path, validate=crashes, repair=refuse)
        )

    assert not path.exists()


def test_untyped_failure_records_nearest_diagnostic_code_or_cause(tmp_path):
    from fi.alk.harness.job import FailureCause

    diag_exc = RuntimeValidationError(
        "runtime",
        "Chat returned no text or tool calls",
        diagnostics=_diagnostics("chat_ingress_failed", "chat_ingress_timeout"),
        failure=None,
    )
    diag_body = _written(tmp_path, "runtime", diag_exc)
    assert (diag_body["domain"], diag_body["code"]) == ("agent", "chat_ingress_failed")

    # Walks __cause__ when the outer exception carries no diagnostics of its own.
    inner = RuntimeValidationError(
        "runtime",
        "inner failure",
        diagnostics=_diagnostics(
            "chat_ingress_configuration_invalid", "chat_ingress_failed"
        ),
    )
    try:
        raise RuntimeValidationError("runtime", "outer wrapper") from inner
    except RuntimeValidationError as wrapped_exc:
        wrapped_body = _written(tmp_path, "runtime", wrapped_exc)
    assert (wrapped_body["domain"], wrapped_body["code"]) == (
        "agent",
        "chat_ingress_configuration_invalid",
    )

    # Falls back to exc.cause.value when no diagnostics are carried.
    cause_exc = RuntimeValidationError(
        "runtime",
        "target timed out",
        cause=FailureCause.CHAT_TARGET_TIMEOUT,
        failure=None,
    )
    cause_body = _written(tmp_path, "runtime", cause_exc)
    assert (cause_body["domain"], cause_body["code"]) == (
        "agent",
        "chat_target_timeout",
    )


def test_source_invariant_review_empty_diagnostic_and_failure_domain(tmp_path):
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.job import FailureDomain, HarnessFailure, HarnessStage

    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="source_data_invariants",
        code="source_invariant_review_empty",
        message="Source data invariant review declared no executable check, so nothing was certified",
    )
    assert diagnostic.code == "source_invariant_review_empty"
    assert diagnostic.domain is FailureDomain.INFRASTRUCTURE
    assert diagnostic.retryable is False

    failure = HarnessFailure(
        domain=FailureDomain.INFRASTRUCTURE,
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        code="source_invariant_review_empty",
        message=diagnostic.redacted_message,
        retryable=False,
    )
    exc = RuntimeValidationError(
        "environment",
        diagnostic.redacted_message,
        diagnostics=(diagnostic,),
        failure=failure,
    )
    body = _written(tmp_path, "environment", exc)
    assert body["domain"] == "harness"
    assert body["code"] == "source_invariant_review_empty"


def test_scenarios_ready_broken_carried_failure_records_harness_domain(tmp_path):
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.job import FailureDomain, HarnessFailure, HarnessStage

    detail = "emergency-red-flag: ready: ReceiptFailure(domain='simulator', code='ready_broken')"
    diag = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_SCENARIOS,
        component="runtime_validation",
        code="ready_condition_invalid",
        message=detail,
    )
    failure = HarnessFailure(
        domain=FailureDomain.SIMULATOR,
        stage=HarnessStage.VALIDATING_SCENARIOS,
        code="ready_broken",
        message=detail,
        retryable=False,
        details={"scenario_keys": ["s1", "s2"], "phase": "ready"},
    )
    exc = RuntimeValidationError("scenarios", detail, diagnostics=(diag,), failure=failure)
    body = _written(tmp_path, "scenarios", exc)
    assert body["domain"] == "harness"
    assert body["code"] == "ready_broken"
    assert body["stage"] == "validating_scenarios"
    assert body["phase"] == "scenarios"


def test_scenarios_untyped_failure_records_harness_domain(tmp_path):
    exc = RuntimeValidationError("scenarios", "untyped scenario phase failure", failure=None)
    body = _written(tmp_path, "scenarios", exc)
    assert body["domain"] == "harness"
    assert body["phase"] == "scenarios"


def test_scenarios_wrapping_agent_process_runtime_error_preserves_agent_domain(tmp_path):
    """A ProcessRuntimeError on the agent process during reset in phase='scenarios' must stay domain='agent'."""
    inner = ProcessRuntimeError("spawn", "spawn_failed", "agent crashed on reset", process="agent")
    try:
        raise RuntimeValidationError("scenarios", "reset failed") from inner
    except RuntimeValidationError as exc:
        body = _written(tmp_path, "scenarios", exc)
    assert body["domain"] == "agent"
    assert body["code"] == "spawn_failed"
    assert body["process"] == "agent"
    assert body["phase"] == "scenarios"


def test_bug25_runtime_isolation_failed_records_harness_without_affecting_other_infra_errors(
    tmp_path,
):
    """Bug #25 + P1-3: runtime_isolation_failed maps to harness, while existing world/source errors keep domain."""
    from fi.alk.harness.job import FailureDomain

    # 1. Harness-side runtime isolation OSError -> domain="harness", code="runtime_isolation_failed".
    iso_cause = ProcessRuntimeError(
        "spawn",
        "runtime_isolation_failed",
        "could not isolate runtime files: PermissionError: [Errno 13] Permission denied: '/work/worlds/w0/runtime'",
        process="agent",
        domain=FailureDomain.INFRASTRUCTURE,
    )
    try:
        raise RuntimeValidationError("runtime", str(iso_cause)) from iso_cause
    except RuntimeValidationError as exc:
        iso_body = _written(tmp_path, "runtime", exc)
    assert iso_body["domain"] == "harness"
    assert iso_body["code"] == "runtime_isolation_failed"
    assert "PermissionError" in iso_body["message"]
    assert "Errno 13" in iso_body["message"]

    # 1b. Same runtime_isolation_failed during scenario reset (phase="scenarios") MUST ALSO record "harness".
    try:
        raise RuntimeValidationError("scenarios", "reset failed") from iso_cause
    except RuntimeValidationError as exc:
        iso_scenarios_body = _written(tmp_path, "scenarios", exc)
    assert iso_scenarios_body["domain"] == "harness"
    assert iso_scenarios_body["code"] == "runtime_isolation_failed"
    assert iso_scenarios_body["phase"] == "scenarios"

    # 1c. Spawn isolation failure carrying runtime_spawn_infrastructure_failed diagnostic MUST ALSO record "harness".
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.job import HarnessStage

    spawn_infra_diag = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="process_runtime",
        code="runtime_spawn_infrastructure_failed",
        message="could not isolate runtime files (step=copy_tree, PermissionError[EACCES]: Permission denied)",
    )
    spawn_infra_cause = ProcessRuntimeError(
        "spawn",
        "spawn_failed",
        "could not isolate runtime files (step=copy_tree, PermissionError[EACCES]: Permission denied)",
        process="agent",
        domain=FailureDomain.INFRASTRUCTURE,
        diagnostics=(spawn_infra_diag,),
    )
    try:
        raise RuntimeValidationError(
            "runtime", str(spawn_infra_cause), diagnostics=(spawn_infra_diag,)
        ) from spawn_infra_cause
    except RuntimeValidationError as exc:
        spawn_infra_body = _written(tmp_path, "runtime", exc)
    assert spawn_infra_body["domain"] == "harness"
    assert spawn_infra_body["code"] == "spawn_failed"

    # 2. Negative guard (P1-3): managed-engine spawn_failed with domain=INFRASTRUCTURE MUST stay "world".
    world_cause = ProcessRuntimeError(
        "spawn",
        "spawn_failed",
        "postgres exited 1",
        process="world-db",
        domain=FailureDomain.INFRASTRUCTURE,
    )
    try:
        raise RuntimeValidationError("runtime", str(world_cause)) from world_cause
    except RuntimeValidationError as exc:
        world_body = _written(tmp_path, "runtime", exc)
    assert world_body["domain"] == "world"

    # 3. Negative guard (P1-3): customer source depends_on_timeout with domain=INFRASTRUCTURE MUST stay "agent".
    dep_cause = ProcessRuntimeError(
        "depends_on",
        "depends_on_timeout",
        "world-api never became ready",
        process="world-api",
        domain=FailureDomain.INFRASTRUCTURE,
    )
    try:
        raise RuntimeValidationError("runtime", str(dep_cause)) from dep_cause
    except RuntimeValidationError as exc:
        dep_body = _written(tmp_path, "runtime", exc)
    assert dep_body["domain"] == "agent"


def test_bug28_cua_certification_soft_problems_record_harness_domain_and_code(tmp_path):
    """Bug #28: cua_certification_failed soft_problems never record domain='agent', code=null, and ignore __context__."""
    from fi.alk.harness.authoring_runtime_validation import RepairProblem

    soft_exc = RuntimeValidationError(
        "environment",
        "cua_certification_failed:reset_idempotency: expects_no_mutation cap exceeded: 2/3",
        severity="soft",
        soft_problems=(
            RepairProblem(
                code="cua_certification_failed:reset_idempotency",
                detail="expects_no_mutation cap exceeded: 2/3",
                severity="soft",
            ),
        ),
    )
    body = _written(tmp_path, "environment", soft_exc)
    assert body["domain"] == "harness"
    assert body["code"] == "cua_certification_failed:reset_idempotency"

    # An unrelated hard error raised inside an `except` block (__context__ only, not __cause__)
    # must NOT inherit the CUA soft problem's harness domain or code.
    try:
        try:
            raise soft_exc
        except RuntimeValidationError:
            raise RuntimeValidationError("runtime", "unrelated hard failure")
    except RuntimeValidationError as unrelated:
        unrelated_body = _written(tmp_path, "runtime", unrelated)
    assert unrelated_body["domain"] == "agent"
    assert unrelated_body["code"] is None
