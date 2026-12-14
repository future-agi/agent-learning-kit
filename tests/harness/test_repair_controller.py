from __future__ import annotations

import random

import pytest

from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairBudgets,
    RepairController,
    RepairOutcome,
    RepairPhase,
)


def _diagnostic(code: str) -> HarnessDiagnostic:
    return HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="test",
        code=code,
        message=f"failure {code}",
    )


def _observation(
    candidate: str,
    *codes: str,
    phase: RepairPhase = RepairPhase.ENVIRONMENT,
) -> CandidateObservation:
    return CandidateObservation(
        candidate_hash=candidate,
        phase=phase,
        diagnostics=tuple(_diagnostic(code) for code in codes),
    )


def test_passing_candidate_is_certified() -> None:
    decision = RepairController().decide(_observation("candidate-a"))

    assert decision.action is RepairAction.CERTIFY


def test_agent_source_and_unsupported_failures_stop_immediately() -> None:
    for code in (
        "agent_tool_argument_invalid",
        "credential_missing",
        "unsupported_source_construct",
    ):
        decision = RepairController().decide(_observation("candidate-a", code))
        assert decision.action is RepairAction.REJECT
        assert "forbids harness repair" in decision.reason


def test_infrastructure_retry_budget_is_per_candidate() -> None:
    controller = RepairController(
        RepairBudgets(
            infrastructure_retries_per_candidate=2,
            infrastructure_initial_backoff_seconds=2,
            infrastructure_jitter_ratio=0,
        ),
        rng=random.Random(7),
    )

    actions = [
        controller.decide(
            _observation("candidate-a", "process_dependency_timeout")
        ).action
        for _ in range(4)
    ]
    other = controller.decide(_observation("candidate-b", "process_dependency_timeout"))

    assert actions == [
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.REJECT,
    ]
    assert other.action is RepairAction.RETRY_INFRASTRUCTURE
    assert [item.retry_after_seconds for item in controller.history.decisions[:3]] == [
        2.0,
        4.0,
        None,
    ]


def test_external_service_outage_does_not_trigger_runtime_reauthoring() -> None:
    controller = RepairController(RepairBudgets(infrastructure_retries_per_candidate=0))

    decision = controller.decide(
        _observation("candidate-a", "external_service_unavailable")
    )

    assert decision.action is RepairAction.REJECT


def test_repeated_compiler_failure_without_new_candidate_is_rejected() -> None:
    controller = RepairController()
    observation = _observation("candidate-a", "schema_type_mismatch")

    assert controller.decide(observation).action is RepairAction.RECOMPILE
    repeated = controller.decide(observation)

    assert repeated.action is RepairAction.REJECT
    assert "without a materially changed candidate" in repeated.reason


def test_compiler_is_applied_before_authoring_for_mixed_failures() -> None:
    decision = RepairController().decide(
        _observation("candidate-a", "schema_type_mismatch", "foreign_key_missing")
    )

    assert decision.action is RepairAction.RECOMPILE
    assert len(decision.diagnostic_fingerprints) == 1


def test_environment_and_scenario_patch_budgets_are_independent() -> None:
    controller = RepairController(
        RepairBudgets(environment_patches=1, scenario_patches=1)
    )

    environment = controller.decide(_observation("env-a", "foreign_key_missing"))
    scenarios = controller.decide(
        _observation(
            "scenarios-a",
            "ready_condition_invalid",
            phase=RepairPhase.SCENARIOS,
        )
    )
    environment_exhausted = controller.decide(
        _observation("env-b", "foreign_key_missing")
    )
    scenarios_exhausted = controller.decide(
        _observation(
            "scenarios-b",
            "ready_condition_invalid",
            phase=RepairPhase.SCENARIOS,
        )
    )

    assert environment.action is RepairAction.PATCH_ENVIRONMENT
    assert scenarios.action is RepairAction.PATCH_SCENARIOS
    assert environment_exhausted.action is RepairAction.REJECT
    assert scenarios_exhausted.action is RepairAction.REJECT


def test_history_contains_value_free_audit_data() -> None:
    controller = RepairController()
    controller.decide(_observation("candidate-a", "schema_type_mismatch"))
    controller.decide(_observation("candidate-b"))

    history = controller.history
    assert [decision.sequence for decision in history.decisions] == [1, 2]
    assert history.compiler_candidates_used == 1
    assert history.environment_patches_used == 0
    assert "failure schema_type_mismatch" not in history.model_dump_json()


def test_repair_result_records_before_after_and_no_op() -> None:
    controller = RepairController()
    decision = controller.decide(_observation("candidate-a", "schema_type_mismatch"))

    result = controller.record_result(
        decision.sequence,
        after_candidate_hash="candidate-a",
        outcome=RepairOutcome.APPLIED,
    )

    assert result.before_candidate_hash == "candidate-a"
    assert result.after_candidate_hash == "candidate-a"
    assert result.outcome is RepairOutcome.NO_MATERIAL_CHANGE
    assert controller.history.results == (result,)

    with pytest.raises(ValueError, match="already_recorded"):
        controller.record_result(
            decision.sequence,
            after_candidate_hash="candidate-b",
            outcome=RepairOutcome.APPLIED,
        )


@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("code", ["chat_ingress_failed", "chat_tool_evidence_unverified"])
def test_chat_setup_hypotheses_are_bounded_and_keep_source_ownership(changed, code):
    from fi.alk.harness.diagnostics import RepairOwner

    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code=code,
        message="Application error",
    )
    controller = RepairController(RepairBudgets(environment_patches=2))
    expected_actions = (
        [
            RepairAction.PATCH_ENVIRONMENT,
            RepairAction.PATCH_ENVIRONMENT,
            RepairAction.REJECT,
        ]
        if changed
        else [RepairAction.PATCH_ENVIRONMENT, RepairAction.REJECT, RepairAction.REJECT]
    )
    for index, expected in enumerate(expected_actions):
        decision = controller.decide(
            CandidateObservation(
                candidate_hash=f"candidate-{index if changed else 0}",
                phase=RepairPhase.ENVIRONMENT,
                diagnostics=(diagnostic,),
            )
        )
        assert decision.action is expected
    assert diagnostic.owner is RepairOwner.SOURCE
    assert controller.history.environment_patches_used == (2 if changed else 1)


@pytest.mark.parametrize(
    "budget,phase,extra,component",
    [
        (0, RepairPhase.ENVIRONMENT, (), "chat_ingress"),
        (4, RepairPhase.SCENARIOS, (), "chat_ingress"),
        (4, RepairPhase.ENVIRONMENT, ("credential_missing",), "chat_ingress"),
        (
            4,
            RepairPhase.ENVIRONMENT,
            ("generated_runtime_plan_invalid",),
            "chat_ingress",
        ),
        (4, RepairPhase.ENVIRONMENT, (), "other"),
    ],
)
def test_chat_dependency_hypothesis_cannot_expand_repair_permission(
    budget, phase, extra, component
):
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component=component,
        code="chat_ingress_failed",
        message="Application error",
    )
    controller = RepairController(RepairBudgets(environment_patches=budget))
    assert (
        controller.decide(
            CandidateObservation(
                candidate_hash="candidate",
                phase=phase,
                diagnostics=(diagnostic,) + tuple(_diagnostic(code) for code in extra),
            )
        ).action
        is RepairAction.REJECT
    )


def test_chat_investigation_cannot_exceed_already_consumed_environment_budget():
    controller = RepairController(RepairBudgets(environment_patches=1))
    assert controller.decide(_observation("first", "generated_runtime_plan_invalid")).action is RepairAction.PATCH_ENVIRONMENT
    diagnostic = HarnessDiagnostic.create(stage=HarnessStage.CONNECTING_AGENT, component="chat_ingress", code="chat_ingress_failed", message="application error")
    assert controller.decide(CandidateObservation(candidate_hash="second", phase=RepairPhase.ENVIRONMENT, diagnostics=(diagnostic,))).action is RepairAction.REJECT


@pytest.mark.parametrize(
    "code", ["external_service_unavailable", "chat_ingress_timeout", "simulator_failed"]
)
def test_ingress_failure_retry_budget_is_stable_and_does_not_reauthor(code):
    controller = RepairController(RepairBudgets(infrastructure_retries_per_candidate=2))
    actions = [controller.decide(_observation("same-candidate", code)).action for _ in range(4)]
    assert actions == [RepairAction.RETRY_INFRASTRUCTURE, RepairAction.RETRY_INFRASTRUCTURE,
                       RepairAction.REJECT, RepairAction.REJECT]
    assert controller.history.environment_patches_used == 0
    assert controller.history.runtime_patches_used == 0
    assert controller.decide(_observation("changed-candidate", code)).action is RepairAction.RETRY_INFRASTRUCTURE


@pytest.mark.parametrize("code", ["ready_condition_invalid", "process_dependency_timeout"])
def test_runtime_budget_is_bounded_and_independent_of_chat_repairs(code):
    controller = RepairController(RepairBudgets(
        runtime_patches=1, environment_patches=1,
        infrastructure_retries_per_candidate=0,
    ))
    runtime = _observation("runtime-a", code, phase=RepairPhase.RUNTIME)
    assert controller.decide(runtime).action is RepairAction.PATCH_ENVIRONMENT
    assert controller.decide(runtime).action is RepairAction.REJECT
    assert controller.decide(_observation(
        "runtime-b", code, phase=RepairPhase.RUNTIME,
    )).action is RepairAction.REJECT
    assert controller.decide(_observation("chat-a", code)).action is RepairAction.PATCH_ENVIRONMENT
    assert controller.decide(_observation("chat-b", code)).action is RepairAction.REJECT
    assert controller.history.runtime_patches_used == 1
    assert controller.history.environment_patches_used == 1


def test_default_runtime_budget_allows_eight_changed_candidates_but_not_repeats():
    controller = RepairController()
    for attempt in range(8):
        observation = _observation(
            f"candidate-{attempt}", "ready_condition_invalid", phase=RepairPhase.RUNTIME,
        )
        assert controller.decide(observation).action is RepairAction.PATCH_ENVIRONMENT
        assert controller.decide(observation).action is RepairAction.REJECT
    assert controller.history.runtime_patches_used == 8
    assert controller.decide(_observation(
        "candidate-8", "ready_condition_invalid", phase=RepairPhase.RUNTIME,
    )).action is RepairAction.REJECT


def test_a_seeded_value_in_a_generated_column_goes_to_authoring_repair() -> None:
    """A value written into a generated column is authored data: recompiling cannot change it,
    so the controller must ask authoring to patch the environment, not recompile then reject."""
    import sqlite3

    from fi.alk.harness.diagnostic_adapters.world_ir import diagnose_world_ir_error
    from fi.alk.harness.repair_controller import CandidateObservation, RepairPhase
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.world_import.sqlite import import_sqlite_world
    from fi.alk.harness.world_ir import WorldIRValidationError

    model = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="orders",
                primary_key=("id",),
                columns=(
                    SourceColumn(
                        name="id",
                        logical_type=LogicalType.STRING,
                        native_type="text",
                        nullable=False,
                        has_default=False,
                    ),
                    SourceColumn(
                        name="total_cents",
                        logical_type=LogicalType.INTEGER,
                        native_type="integer",
                        nullable=True,
                        has_default=False,
                        generated=True,
                    ),
                ),
            ),
        ),
    )
    database = sqlite3.connect(":memory:")
    database.execute("CREATE TABLE orders (id TEXT, total_cents INTEGER)")
    database.execute("INSERT INTO orders VALUES ('o1', 1200)")
    try:
        import_sqlite_world(database, model)
    except WorldIRValidationError as error:
        diagnostics = diagnose_world_ir_error(error)
    else:
        raise AssertionError("a value in a generated column must be refused")

    assert [one.code for one in diagnostics] == ["generated_column_authored"]
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="cand-a",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=diagnostics,
        )
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT


def test_an_unreadable_generated_world_ir_ends_the_candidate(
    tmp_path, monkeypatch
) -> None:
    """A corrupt generated world-ir.json is not authored data, and nothing regenerates it yet:
    the candidate ends there, never retried unchanged or sent to authoring."""
    import sys
    import types
    from contextlib import nullcontext

    from fi.alk.harness import process_runtime as pr

    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )
    world_ir = tmp_path / "world-ir.json"
    world_ir.write_text("{not json")
    with pytest.raises(pr.GenericWorldSeedError) as raised:
        pr.apply_postgres_world_ir(
            world_ir,
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest="a" * 64,
        )

    diagnostics = raised.value.diagnostics
    assert [one.code for one in diagnostics] == ["world_ir_artifact_invalid"]
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="cand-a",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=diagnostics,
        )
    )
    assert decision.action is RepairAction.REJECT
    assert diagnostics[0].repair_strategy is None


def test_infrastructure_stagnation_caps_identical_failure_across_patched_candidates() -> None:
    """Patches that change candidate_hash without changing the infrastructure failure must stop
    after infrastructure_stagnation_patches instead of burning all 8 runtime patches."""
    controller = RepairController(
        RepairBudgets(
            runtime_patches=8,
            infrastructure_retries_per_candidate=1,
            infrastructure_stagnation_patches=2,
        )
    )
    diag = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="runtime",
        code="process_dependency_timeout",
        message="agent readiness probe did not pass within 180.0s",
    )

    def _exhaust_and_decide(cand: str, d: HarnessDiagnostic):
        first = controller.decide(
            CandidateObservation(candidate_hash=cand, phase=RepairPhase.RUNTIME, diagnostics=(d,))
        )
        assert first.action is RepairAction.RETRY_INFRASTRUCTURE
        controller.record_result(
            first.sequence, after_candidate_hash=cand, outcome=RepairOutcome.APPLIED
        )
        return controller.decide(
            CandidateObservation(candidate_hash=cand, phase=RepairPhase.RUNTIME, diagnostics=(d,))
        )

    # Candidate 1 -> patch 1 allowed
    d1 = _exhaust_and_decide("cand-1", diag)
    assert d1.action is RepairAction.PATCH_ENVIRONMENT
    controller.record_result(d1.sequence, after_candidate_hash="cand-2", outcome=RepairOutcome.APPLIED)

    # Candidate 2 (same failure) -> patch 2 allowed
    d2 = _exhaust_and_decide("cand-2", diag)
    assert d2.action is RepairAction.PATCH_ENVIRONMENT
    controller.record_result(d2.sequence, after_candidate_hash="cand-3", outcome=RepairOutcome.APPLIED)

    # Candidate 3 (still same failure) -> REJECT due to stagnation, well before 8 runtime patches
    d3 = _exhaust_and_decide("cand-3", diag)
    assert d3.action is RepairAction.REJECT
    assert "did not move the failure" in d3.reason
    assert controller.history.runtime_patches_used == 2

    # A *different* infrastructure failure fingerprint still gets its own fresh stagnation budget
    other_diag = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="tools-api",
        code="tool_endpoint_unreachable",
        message="tools-api refused connection",
    )
    d4 = _exhaust_and_decide("cand-4", other_diag)
    assert d4.action is RepairAction.PATCH_ENVIRONMENT


def _setup_deadline_harness(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness import authoring_runtime_validation as arv

    source = tmp_path / "src"
    source.mkdir()
    authoring = tmp_path / "auth"
    (authoring / "generic-harness").mkdir(parents=True)
    (authoring / "contract.json").write_text('{"modality": "chat"}\n', encoding="utf-8")

    now = [1000.0]
    mono = [100.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(arv, "_held_clock", lambda: mono[0])
    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    return arv, job, source, authoring, now, mono


def test_validate_and_repair_stops_at_deadline_before_next_repair_round(
    tmp_path, monkeypatch
) -> None:
    """When remaining time before deadline_at fits DEADLINE_MARGIN_SECONDS alone but not
    attempt_seconds + DEADLINE_MARGIN_SECONDS + retry backoff, _validate_and_repair must
    stop cleanly, record RepairOutcome.FAILED, and skip sleeper/repair."""
    import asyncio
    import json

    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    arv, job, source, authoring, now, mono = _setup_deadline_harness(tmp_path, monkeypatch)
    calls = {"validate": 0, "repair": 0, "sleep": 0}

    async def fake_validate(job, src, auth):
        calls["validate"] += 1
        # Validation takes 90s; leaves DEADLINE_MARGIN_SECONDS + 50s remaining (exceeds
        # margin + ~1s retry backoff, so only reserving attempt_seconds triggers the stop).
        now[0] = 1090.0
        mono[0] = 190.0
        diag = HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component="runtime",
            code="process_dependency_timeout",
            message="timed out",
        )
        raise arv.RuntimeValidationError("runtime", "timed out", diagnostics=(diag,))

    async def fake_repair(phase, guidance):
        calls["repair"] += 1
        return 0

    async def fake_sleeper(seconds):
        calls["sleep"] += 1

    with pytest.raises(arv.RuntimeValidationError, match="timed out"):
        asyncio.run(
            arv.validate_and_repair(
                job,
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                sleeper=fake_sleeper,
                deadline_at=1090.0 + DEADLINE_MARGIN_SECONDS + 50.0,
            )
        )
    assert calls == {"validate": 1, "repair": 0, "sleep": 0}
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text(encoding="utf-8")
    )
    assert len(history["decisions"]) == 1
    assert history["decisions"][0]["action"] == "retry_infrastructure"
    assert len(history["results"]) == 1
    assert history["results"][0]["outcome"] == "failed"


def test_validate_and_repair_continues_when_deadline_has_headroom(
    tmp_path, monkeypatch
) -> None:
    """Negative control: when remaining time comfortably exceeds attempt_seconds +
    DEADLINE_MARGIN_SECONDS + retry backoff, the loop retries and certifies on recovery."""
    import asyncio
    import json

    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    arv, job, source, authoring, now, mono = _setup_deadline_harness(tmp_path, monkeypatch)
    calls = {"validate": 0, "repair": 0, "sleep": 0}

    async def fake_validate(job, src, auth):
        calls["validate"] += 1
        now[0] += 90.0
        mono[0] += 90.0
        if calls["validate"] == 1:
            diag = HarnessDiagnostic.create(
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                component="runtime",
                code="process_dependency_timeout",
                message="timed out once",
            )
            raise arv.RuntimeValidationError("runtime", "timed out once", diagnostics=(diag,))
        return 1

    async def fake_repair(phase, guidance):
        calls["repair"] += 1
        return 0

    async def fake_sleeper(seconds):
        calls["sleep"] += 1

    asyncio.run(
        arv.validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            sleeper=fake_sleeper,
            deadline_at=1090.0 + DEADLINE_MARGIN_SECONDS + 200.0,
        )
    )
    assert calls == {"validate": 2, "repair": 0, "sleep": 1}
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text(encoding="utf-8")
    )
    assert [d["action"] for d in history["decisions"]] == ["retry_infrastructure", "certify"]
    assert history["results"][0]["outcome"] == "applied"


def test_validate_and_repair_stops_at_deadline_on_patch_environment_decision(
    tmp_path, monkeypatch
) -> None:
    """Deadline headroom check must also stop before a PATCH_ENVIRONMENT repair round (needed == 0)."""
    import asyncio
    import json

    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    arv, job, source, authoring, now, mono = _setup_deadline_harness(tmp_path, monkeypatch)
    calls = {"validate": 0, "repair": 0}

    async def fake_validate(job, src, auth):
        calls["validate"] += 1
        now[0] = 1090.0
        mono[0] = 190.0
        diag = HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component="runtime",
            code="process_dependency_timeout",
            message="timed out",
        )
        raise arv.RuntimeValidationError("runtime", "timed out", diagnostics=(diag,))

    async def fake_repair(phase, guidance):
        calls["repair"] += 1
        return 0

    controller = RepairController(RepairBudgets(infrastructure_retries_per_candidate=0))
    with pytest.raises(arv.RuntimeValidationError, match="timed out"):
        asyncio.run(
            arv.validate_and_repair(
                job,
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=controller,
                deadline_at=1090.0 + DEADLINE_MARGIN_SECONDS + 50.0,
            )
        )
    assert calls == {"validate": 1, "repair": 0}
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text(encoding="utf-8")
    )
    assert len(history["decisions"]) == 1
    assert history["decisions"][0]["action"] == "patch_environment"
    assert len(history["results"]) == 1
    assert history["results"][0]["outcome"] == "failed"


def test_validate_and_repair_seals_soft_cua_error_when_deadline_exhausted(
    tmp_path, monkeypatch
) -> None:
    """When deadline headroom runs out on a soft-only CUA error, _validate_and_repair
    must seal the eval-only outcome instead of raising."""
    import asyncio
    import json

    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    arv, job, source, authoring, now, mono = _setup_deadline_harness(tmp_path, monkeypatch)
    calls = {"validate": 0, "repair": 0}

    async def fake_validate(job, src, auth):
        calls["validate"] += 1
        now[0] = 1090.0
        mono[0] = 190.0
        diag = HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component="runtime",
            code="process_dependency_timeout",
            message="soft cua failure",
        )
        raise arv.RuntimeValidationError(
            "runtime",
            "soft cua failure",
            diagnostics=(diag,),
            severity="soft",
            soft_problems=(
                arv.RepairProblem(
                    code="cua_certification_failed:reference_rollout",
                    detail="reference rollout missed soft gate",
                    severity="soft",
                ),
            ),
        )

    async def fake_repair(phase, guidance):
        calls["repair"] += 1
        return 0

    controller = RepairController(RepairBudgets(infrastructure_retries_per_candidate=0))
    outcome = asyncio.run(
        arv.validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
            deadline_at=1090.0 + DEADLINE_MARGIN_SECONDS + 50.0,
        )
    )
    assert isinstance(outcome, arv.ValidationRepairOutcome)
    assert calls == {"validate": 1, "repair": 0}
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text(encoding="utf-8")
    )
    assert len(history["decisions"]) == 1
    assert history["decisions"][0]["action"] == "patch_environment"
    assert len(history["results"]) == 1
    assert history["results"][0]["outcome"] == "failed"
    validation = json.loads((authoring / "runtime-validation.json").read_text(encoding="utf-8"))
    assert validation["status"] == "passed"
    assert validation["rl_eligible"] is False
    assert validation["rl_blocked_reason"] == "cua_certification_failed"
