"""Tests for feature switches, kit_adapt hook, ledger idempotency, isolation, and controller reopen."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import authoring_runtime_validation as arv
from fi.alk.harness import features, kit_adapt
from fi.alk.harness.authoring_runtime_validation import (
    RepairProblem,
    RuntimeValidationError,
    _generic_candidate_hash,
    validate_and_repair,
)
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairBudgets,
    RepairController,
    RepairOutcome,
    RepairPhase,
)


def _diagnostic(code: str, *, component: str = "test") -> HarnessDiagnostic:
    return HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component=component,
        code=code,
        message=f"failure {code}",
    )


def _job(alk_features: dict[str, Any] | None = None) -> SimpleNamespace:
    metadata: dict[str, Any] = {"generic_harness_v1": True}
    if alk_features is not None:
        metadata["alk_features"] = alk_features
    return SimpleNamespace(metadata=metadata, scenario_count=1)


# --- C1: features.py & registry integrity ---


def test_every_registered_adapter_feature_is_declared() -> None:
    for adapter in kit_adapt.ADAPTERS:
        assert adapter.feature in features.FEATURES, (
            f"adapter {adapter.name!r} references undeclared feature {adapter.feature!r}"
        )


@pytest.mark.parametrize(
    "env_var",
    ["ALK_FEATURES_FORCE_OFF", "ALK_FEATURES_ALL"],
)
def test_features_unknown_name_raises_key_error(
    monkeypatch: pytest.MonkeyPatch, env_var: str
) -> None:
    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.setenv(env_var, "1")
    with pytest.raises(KeyError, match="nonexistent"):
        features.enabled("nonexistent")


def test_features_precedence_and_strict_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_DEMO_LEVER", raising=False)

    assert features.enabled("demo_lever") is False
    assert features.enabled("demo_lever", _job({"demo_lever": "true"})) is False
    assert features.enabled("demo_lever", _job({"demo_lever": 1})) is False
    assert features.enabled("demo_lever", _job({"demo_lever": True})) is True

    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")
    assert features.enabled("demo_lever") is True
    monkeypatch.delenv("ALK_FEATURE_DEMO_LEVER", raising=False)

    monkeypatch.setenv("ALK_FEATURES_ALL", "1")
    assert features.enabled("demo_lever") is True

    # ALK_FEATURES_FORCE_OFF=1 wins over everything, including job metadata and ALL.
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")
    assert features.enabled("demo_lever", _job({"demo_lever": True})) is False


# --- Case 1: Empty registry re-raises identical exception ---


def test_empty_registry_reraises_identical_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    raised = RuntimeValidationError(
        "environment",
        "source_schema_alembic_unsupported: custom TypeDecorator",
        diagnostics=(_diagnostic("unsupported_source_construct"),),
    )

    async def fake_validate(*_args: Any) -> int:
        raise raised

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("REJECT decision must not call model repair")

    controller = RepairController()
    monkeypatch.setattr(kit_adapt, "ADAPTERS", ())
    assert kit_adapt.ADAPTERS == ()

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=controller,
            )
        )

    assert exc_info.value is raised
    assert [d.action for d in controller.history.decisions] == [RepairAction.REJECT]
    assert not (authoring / kit_adapt.LEDGER).exists()


# --- Case 2: Registered adapter whose feature is off is not called ---


def test_registered_adapter_with_feature_off_is_not_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    calls: list[str] = []

    class _Adapter:
        name = "demo_adapter"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            calls.append("applies")
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            calls.append("call")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_DEMO_LEVER", raising=False)

    async def fake_validate(*_args: Any) -> int:
        raise RuntimeValidationError(
            "environment",
            "unsupported failure",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("REJECT must not call model repair")

    with pytest.raises(RuntimeValidationError, match="unsupported failure"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert calls == []
    assert not (authoring / kit_adapt.LEDGER).exists()


# --- Case 3: Non-terminal decisions never call adapters ---


@pytest.mark.parametrize(
    ("code", "expected_first_action"),
    [
        ("foreign_key_missing", RepairAction.PATCH_ENVIRONMENT),
        ("schema_type_mismatch", RepairAction.RECOMPILE),
        ("process_dependency_timeout", RepairAction.RETRY_INFRASTRUCTURE),
    ],
)
def test_non_terminal_decisions_never_call_adapters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    expected_first_action: RepairAction,
) -> None:
    """Non-terminal decisions whose repair/retry completes without terminally aborting
    never invoke kit adapters (failed repairs that would otherwise raise fall through
    to the terminal adaptation hook)."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    adapter_calls: list[str] = []

    class _RecordingAdapter:
        name = "always_on"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            adapter_calls.append("applies")
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            adapter_calls.append("call")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_RecordingAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    attempts = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeValidationError(
                "environment",
                f"non-terminal {code}",
                diagnostics=(_diagnostic(code),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        (authoring / "contract.json").write_text(
            '{"repaired": true}\n', encoding="utf-8"
        )
        return 0

    async def fake_sleeper(_seconds: float) -> None:
        return None

    controller = RepairController(
        RepairBudgets(
            infrastructure_retries_per_candidate=1,
            infrastructure_initial_backoff_seconds=0,
            infrastructure_jitter_ratio=0,
        )
    )
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
            sleeper=fake_sleeper,
        )
    )

    assert controller.history.decisions[0].action is expected_first_action
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY
    assert adapter_calls == []


# --- Case 4: Ledger writes before call, stops second run, preserves structured rejection ---


def test_ledger_writes_before_call_and_stops_second_run_on_same_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    ledger_path = authoring / kit_adapt.LEDGER
    observed_in_flight: list[dict[str, Any]] = []
    call_count = 0

    class _CrashingAdapter:
        name = "crash_once"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal call_count
            call_count += 1
            # Ledger must already be persisted BEFORE adapter executes.
            assert ledger_path.is_file()
            observed_in_flight.append(
                json.loads(ledger_path.read_text(encoding="utf-8"))
            )
            raise RuntimeError("simulated adapter crash")

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_CrashingAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        return 1

    # Different port digits should hash to the exact same signature.
    ctx1 = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "failed on port 5432 attempt 1"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    ctx2 = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "failed on port 15432 attempt 99"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 300.0,
    )

    assert kit_adapt.signature(_CrashingAdapter(), ctx1) == kit_adapt.signature(
        _CrashingAdapter(), ctx2
    )

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.kit_adapt"):
        first = asyncio.run(kit_adapt.adapt(ctx1))

    assert first is None
    assert call_count == 1
    assert observed_in_flight[0]["attempts"][0]["outcome"] == "started"
    assert any("crash_once failed" in rec.message for rec in caplog.records)

    recorded = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert recorded["attempts"][0]["outcome"] == "error"

    # Second call with the same masked signature must NOT re-run the adapter.
    second = asyncio.run(kit_adapt.adapt(ctx2))
    assert second is None
    assert call_count == 1


def test_adapter_exception_in_hook_preserves_original_runtime_validation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _ExplodingAdapter:
        name = "exploding"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            raise ValueError("internal adapter bug")

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_ExplodingAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    original = RuntimeValidationError(
        "environment",
        "typed rejection reason",
        diagnostics=(_diagnostic("unsupported_source_construct"),),
    )

    async def fake_validate(*_args: Any) -> int:
        raise original

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert exc_info.value is original


def test_corrupt_ledger_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    ledger_path = authoring / kit_adapt.LEDGER
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text("{not valid json", encoding="utf-8")

    called = False

    class _Adapter:
        name = "demo"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal called
            called = True
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "failed"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 300.0,
    )

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.kit_adapt"):
        assert asyncio.run(kit_adapt.adapt(ctx)) is None
    assert called is False
    assert any("unreadable" in rec.message for rec in caplog.records)


# --- Case 5: Adapter with requires_isolation is skipped under FIXED_USER ---


def test_requires_isolation_skipped_under_fixed_user_and_runs_under_per_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    calls: list[str] = []

    class _IsolatedAdapter:
        name = "isolated_lever"
        feature = "demo_lever"
        requires_isolation = True

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            calls.append("ran")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_IsolatedAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "install failed"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 300.0,
    )

    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.FIXED_USER)
    assert asyncio.run(kit_adapt.adapt(ctx)) is None
    assert calls == []
    assert not (authoring / kit_adapt.LEDGER).exists()

    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.PER_USER)
    adapted = asyncio.run(kit_adapt.adapt(ctx))
    assert adapted == kit_adapt.Adapted(adapter="isolated_lever")
    assert calls == ["ran"]


# --- Case 6: Controller accepts the next observation after an APPLIED result ---


def test_controller_reopen_and_accepts_next_observation_after_applied() -> None:
    controller = RepairController()
    first = controller.decide(
        CandidateObservation(
            candidate_hash="cand-1",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )
    )
    assert first.action is RepairAction.REJECT

    # Without reopen(), recording a result on REJECT remains forbidden.
    with pytest.raises(
        ValueError, match="terminal_repair_decision_has_no_execution_result"
    ):
        controller.record_result(
            first.sequence,
            after_candidate_hash="cand-2",
            outcome=RepairOutcome.APPLIED,
        )

    # Unknown sequence and non-REJECT decisions cannot be reopened.
    with pytest.raises(ValueError, match="repair_decision_sequence_unknown"):
        controller.reopen(0)
    with pytest.raises(ValueError, match="repair_decision_sequence_unknown"):
        controller.reopen(99)

    controller.reopen(first.sequence)
    recorded = controller.record_result(
        first.sequence,
        after_candidate_hash="cand-2",
        outcome=RepairOutcome.APPLIED,
    )
    assert recorded.decision_sequence == first.sequence
    assert recorded.action is RepairAction.REJECT
    assert recorded.before_candidate_hash == "cand-1"
    assert recorded.after_candidate_hash == "cand-2"
    assert recorded.outcome is RepairOutcome.APPLIED

    # A reopened REJECT whose candidate hash did not change is downgraded to NO_MATERIAL_CHANGE.
    second = controller.decide(
        CandidateObservation(
            candidate_hash="cand-2",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )
    )
    assert second.action is RepairAction.REJECT
    controller.reopen(second.sequence)
    unchanged = controller.record_result(
        second.sequence,
        after_candidate_hash="cand-2",
        outcome=RepairOutcome.APPLIED,
    )
    assert unchanged.outcome is RepairOutcome.NO_MATERIAL_CHANGE

    # Controller accepts a subsequent observation and certifies it.
    certified = controller.decide(
        CandidateObservation(
            candidate_hash="cand-3",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=(),
        )
    )
    assert certified.action is RepairAction.CERTIFY
    assert certified.sequence == 3

    with pytest.raises(ValueError, match="only_terminal_decision_can_be_reopened"):
        controller.reopen(certified.sequence)

    # Non-terminal repair decisions (e.g. PATCH_ENVIRONMENT) cannot be reopened either.
    patch_controller = RepairController()
    patch_decision = patch_controller.decide(
        CandidateObservation(
            candidate_hash="cand-p1",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=(_diagnostic("foreign_key_missing"),),
        )
    )
    assert patch_decision.action is RepairAction.PATCH_ENVIRONMENT
    with pytest.raises(ValueError, match="only_terminal_decision_can_be_reopened"):
        patch_controller.reopen(patch_decision.sequence)


def test_hook_applies_adapter_updates_candidate_hash_and_certifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")

    before_hash = _generic_candidate_hash(source, authoring)

    class _SchemaCaptureAdapter:
        name = "live_schema"
        feature = "live_schema"
        requires_isolation = False

        def applies(self, ctx: kit_adapt.AdaptContext) -> bool:
            return "source_schema_alembic_unsupported" in str(ctx.exc)

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            out = ctx.authoring / "generic-harness" / "live-source-schema.sql"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                "CREATE TABLE demo (id INT PRIMARY KEY);\n", encoding="utf-8"
            )
            updated_job = _job({"live_schema": True})
            updated_job.metadata["adapted_by"] = self.name
            return kit_adapt.Adapted(adapter=self.name, job=updated_job)

    monkeypatch.setattr(features, "FEATURES", ("live_schema",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_SchemaCaptureAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_LIVE_SCHEMA", "1")

    seen_jobs: list[Any] = []

    async def fake_validate(job: Any, _src: Path, auth: Path) -> int:
        seen_jobs.append(job)
        if not (auth / "generic-harness" / "live-source-schema.sql").is_file():
            raise RuntimeValidationError(
                "environment",
                "source_schema_alembic_unsupported: custom TypeDecorator",
                diagnostics=(_diagnostic("unsupported_source_construct"),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run when adapter resolves REJECT")

    # Even with zero repair budgets, the hook still has bounded room to re-validate.
    controller = RepairController(
        RepairBudgets(
            compiler_candidates=0,
            runtime_patches=0,
            environment_patches=0,
            scenario_patches=0,
            infrastructure_retries_per_candidate=0,
            held_case_rounds=0,
        )
    )
    outcome = asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
        )
    )
    assert outcome is not None

    assert len(seen_jobs) == 2
    assert seen_jobs[1].metadata.get("adapted_by") == "live_schema"
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.REJECT,
        RepairAction.CERTIFY,
    ]
    assert len(controller.history.results) == 1
    result = controller.history.results[0]
    assert result.outcome is RepairOutcome.APPLIED
    assert result.before_candidate_hash == before_hash
    assert result.after_candidate_hash != before_hash
    assert controller.history.decisions[1].candidate_hash == result.after_candidate_hash


def test_max_kit_adaptations_cap_stops_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    adapt_calls = 0

    class _LoopingAdapter:
        name = "looping"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapt_calls
            adapt_calls += 1
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"step": adapt_calls}), encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_LoopingAdapter(),))
    monkeypatch.setattr(arv, "_MAX_KIT_ADAPTATIONS", 2)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    labels = ["alpha", "beta", "gamma", "delta"]
    validate_calls = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal validate_calls
        label = labels[validate_calls]
        validate_calls += 1
        raise RuntimeValidationError(
            "environment",
            f"distinct error {label}",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    with pytest.raises(RuntimeValidationError, match="distinct error gamma"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert adapt_calls == 2
    assert validate_calls == 3


def test_soft_only_error_skips_kit_adapt_and_seals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    adapter_called = False

    class _Adapter:
        name = "demo"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapter_called
            adapter_called = True
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        raise RuntimeValidationError(
            "environment",
            "soft cua failure",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
            severity="soft",
            soft_problems=(
                RepairProblem(
                    code="cua_soft_check",
                    detail="soft only",
                    severity="soft",
                ),
            ),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    outcome = asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=RepairController(),
        )
    )

    assert adapter_called is False
    assert outcome.rl_eligible is False


def test_malformed_ledger_missing_signature_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    ledger_path = authoring / kit_adapt.LEDGER
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        json.dumps({"attempts": [{"adapter": "x"}]}), encoding="utf-8"
    )

    called = False

    class _Adapter:
        name = "demo"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal called
            called = True
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "failed"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    assert asyncio.run(kit_adapt.adapt(ctx)) is None
    assert called is False


def test_applies_exception_and_ledger_write_failure_preserve_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    second_called = False

    class _BadApplies:
        name = "bad_applies"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            raise AttributeError("broken predicate")

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            pytest.fail("must not run when applies raises")

    class _GoodAdapter:
        name = "good"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal second_called
            second_called = True
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_BadApplies(), _GoodAdapter()))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    # Simulate read-only / failing disk on ledger write: second adapter must NOT be called,
    # and the original RuntimeValidationError must propagate through validate_and_repair.
    def _fail_write(_path: Path, _attempts: list[dict[str, Any]]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(kit_adapt, "_write_ledger", _fail_write)

    original = RuntimeValidationError(
        "environment",
        "typed failure",
        diagnostics=(_diagnostic("unsupported_source_construct"),),
    )

    async def fake_validate(*_args: Any) -> int:
        raise original

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    with (
        caplog.at_level(logging.WARNING, logger="fi.alk.harness.kit_adapt"),
        pytest.raises(RuntimeValidationError) as exc_info,
    ):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert exc_info.value is original
    assert second_called is False
    assert any("bad_applies.applies failed" in r.message for r in caplog.records)
    assert any("ledger write failed" in r.message for r in caplog.records)


def test_no_material_change_adaptation_falls_through_without_revalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _NoOpAdapter:
        name = "noop"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            # Writes nothing to authoring and returns no replacement job.
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_NoOpAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError(
            "environment",
            "unchanged failure",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    controller = RepairController()
    with pytest.raises(RuntimeValidationError, match="unchanged failure"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=controller,
            )
        )

    assert validate_calls == 1
    # Must NOT record a result on the decision when falling through, so a downstream
    # ASK handler (ALK-2/ALK-6) can still record its own result without ValueError.
    assert controller.history.results == ()


def test_hook_dedupes_via_ledger_when_failure_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    adapter_calls = 0

    class _WritingButInsufficientAdapter:
        name = "once_only"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapter_calls
            adapter_calls += 1
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"attempt": adapter_calls}), encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_WritingButInsufficientAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError(
            "environment",
            f"still failing on port {5000 + validate_calls}",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    with pytest.raises(RuntimeValidationError, match="still failing on port 5002"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert adapter_calls == 1
    assert validate_calls == 2


def test_deadline_headroom_skips_before_and_stops_after_adaptation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    adapter_calls = 0
    now = 1000.0
    monkeypatch.setattr(arv, "_wall_clock", lambda: now)

    class _SlowAdapter:
        name = "slow"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapter_calls, now
            adapter_calls += 1
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"done": true}\n', encoding="utf-8")
            # Advance clock past deadline during adapter execution.
            now += 10_000.0
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_SlowAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        raise RuntimeValidationError(
            "environment",
            "deadline failure",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    # 1. Headroom already <= 0 before adapter -> adapter is never called.
    with pytest.raises(RuntimeValidationError, match="deadline failure"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
                deadline_at=now - 1.0,
            )
        )
    assert adapter_calls == 0

    # 2. Headroom positive before adapter, exhausted during adapter -> no second validation,
    #    and repair history does not record a false APPLIED result.
    controller = RepairController()
    with pytest.raises(RuntimeValidationError, match="deadline failure"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=controller,
                deadline_at=now + 1000.0,
            )
        )
    assert adapter_calls == 1
    assert controller.history.results == ()


def test_readiness_only_path_runs_kit_adapt_on_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _ReadinessAdapter:
        name = "readiness_fix"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"ready": true}\n', encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_ReadinessAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(_job_arg: Any, _src: Path, auth: Path) -> int:
        if not (auth / "generic-harness" / "observed.json").is_file():
            raise RuntimeValidationError(
                "runtime",
                "readiness rejected",
                diagnostics=(_diagnostic("unsupported_source_construct"),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
            readiness_only=True,
        )
    )
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.REJECT,
        RepairAction.CERTIFY,
    ]
    assert (authoring / "generic-harness" / "readiness-repair-history.json").is_file()


def test_adapted_candidate_keeps_its_full_infrastructure_retry_allowance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When all repair budgets are 0 and infrastructure_retries_per_candidate=1:
    pass 1 RETRY -> pass 2 REJECT -> adapter creates new candidate hash ->
    pass 3 RETRY (fresh allowance) -> pass 4 CERTIFY."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _ObservedAdapter:
        name = "observe_fix"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"adapted": true}\n', encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_ObservedAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal validate_calls
        validate_calls += 1
        if validate_calls in (1, 2, 3):
            raise RuntimeValidationError(
                "environment",
                f"transient timeout attempt {validate_calls}",
                diagnostics=(_diagnostic("process_dependency_timeout"),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    async def fake_sleeper(_seconds: float) -> None:
        return None

    controller = RepairController(
        RepairBudgets(
            compiler_candidates=0,
            runtime_patches=0,
            environment_patches=0,
            scenario_patches=0,
            infrastructure_retries_per_candidate=1,
            infrastructure_initial_backoff_seconds=0,
            infrastructure_jitter_ratio=0,
            held_case_rounds=0,
        )
    )
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
            sleeper=fake_sleeper,
        )
    )

    assert validate_calls == 4
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.REJECT,
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.CERTIFY,
    ]


def test_cancelled_error_records_ledger_error_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _CancellingAdapter:
        name = "canceller"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            raise asyncio.CancelledError()

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_CancellingAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "failed"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 300.0,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(kit_adapt.adapt(ctx))

    recorded = json.loads((authoring / kit_adapt.LEDGER).read_text(encoding="utf-8"))
    assert recorded["attempts"][0]["outcome"] == "error"


def test_no_material_change_ignores_files_rewritten_during_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If validation itself mutates authoring before failing, an adapter that writes nothing
    must still be detected as no-material-change against the post-validation pre_adapt_hash."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _NoOpAdapter:
        name = "noop"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_NoOpAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0

    async def fake_validate(_job_arg: Any, _src: Path, auth: Path) -> int:
        nonlocal validate_calls
        validate_calls += 1
        # Validation rewrites a hashed file (like record_proven_input_files writing scenario.json).
        scenario_file = auth / "scenarios" / "one" / "scenario.json"
        scenario_file.parent.mkdir(parents=True, exist_ok=True)
        scenario_file.write_text('{"proven": true}\n', encoding="utf-8")
        raise RuntimeValidationError(
            "environment",
            "still rejected",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    controller = RepairController()
    with pytest.raises(RuntimeValidationError, match="still rejected"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=controller,
            )
        )

    assert validate_calls == 1
    assert controller.history.results == ()


def test_adapter_returning_updated_job_without_file_change_revalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _JobOnlyAdapter:
        name = "job_answer"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            updated = _job({"demo_lever": True})
            updated.metadata["answer"] = "app:main"
            return kit_adapt.Adapted(adapter=self.name, job=updated)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_JobOnlyAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(job_arg: Any, _src: Path, _auth: Path) -> int:
        if job_arg.metadata.get("answer") != "app:main":
            raise RuntimeValidationError(
                "environment",
                "ambiguous entrypoint",
                diagnostics=(_diagnostic("unsupported_source_construct"),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
        )
    )
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.REJECT,
        RepairAction.CERTIFY,
    ]


def test_flags_off_with_registered_adapter_does_not_rehash_or_log_headroom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When all features are off, a registered adapter must cause zero extra hashing
    and zero headroom-exhaustion log lines, keeping flags-off jobs byte-identical."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _Adapter:
        name = "demo_adapter"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            pytest.fail("applies must not run when feature is off")

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            pytest.fail("adapter must not run when feature is off")

    hash_calls = 0
    real_hash = arv._generic_candidate_hash

    def _counting_hash(src: Path, auth: Path) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return real_hash(src, auth)

    now = 1000.0
    monkeypatch.setattr(arv, "_wall_clock", lambda: now)
    monkeypatch.setattr(arv, "_generic_candidate_hash", _counting_hash)
    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_DEMO_LEVER", raising=False)

    async def fake_validate(*_args: Any) -> int:
        raise RuntimeValidationError(
            "environment",
            "flags-off rejection",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    with pytest.raises(RuntimeValidationError, match="flags-off rejection"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
                deadline_at=now - 10.0,
            )
        )

    # Only the single initial candidate_hash at loop entry ran — zero kit-adapt hashing.
    assert hash_calls == 1
    assert "skipping kit adaptation" not in capsys.readouterr().out
    assert not (authoring / kit_adapt.LEDGER).exists()


def test_reopen_supports_future_terminal_actions_such_as_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ALK-2 adds RepairAction.ASK (calling record_result directly without reopen),
    and ALK-6 adds ASK to _KIT_TERMINAL (calling reopen + record_result). Both paths
    must work without requiring controller changes."""
    from fi.alk.harness import repair_controller as rc
    from fi.alk.harness.repair_controller import RepairAttemptResult, RepairDecision

    # Bypass Pydantic's current RepairAction enum validation while exercising the real
    # reopen() / record_result() control-flow guards with a future "ask" action value.
    monkeypatch.setattr(
        rc,
        "RepairAttemptResult",
        lambda **kwargs: RepairAttemptResult.model_construct(**kwargs),
    )

    fake_ask = RepairDecision.model_construct(
        sequence=1,
        candidate_hash="sha256:ask0",
        action="ask",  # type: ignore[arg-type]
        reason="needs_user_input",
        diagnostic_fingerprints=(),
        repair_strategies=(),
        retry_after_seconds=None,
    )

    # ALK-2 path: un-reopened ASK records APPLIED directly (even with unchanged candidate hash).
    controller_alk2 = RepairController()
    controller_alk2._history.append(fake_ask)
    alk2_recorded = controller_alk2.record_result(
        1, after_candidate_hash="sha256:ask0", outcome=RepairOutcome.APPLIED
    )
    assert alk2_recorded.outcome is RepairOutcome.APPLIED

    # ALK-6 path: reopened ASK with changed hash records APPLIED.
    controller_alk6 = RepairController()
    controller_alk6._history.append(fake_ask)
    controller_alk6.reopen(1)
    alk6_recorded = controller_alk6.record_result(
        1, after_candidate_hash="sha256:ask1", outcome=RepairOutcome.APPLIED
    )
    assert alk6_recorded.outcome is RepairOutcome.APPLIED

    # ALK-6 path: reopened ASK with unchanged hash downgrades to NO_MATERIAL_CHANGE.
    controller_noop = RepairController()
    controller_noop._history.append(fake_ask)
    controller_noop.reopen(1)
    downgraded = controller_noop.record_result(
        1, after_candidate_hash="sha256:ask0", outcome=RepairOutcome.APPLIED
    )
    assert downgraded.outcome is RepairOutcome.NO_MATERIAL_CHANGE


def test_adapt_skips_disabled_adapter_when_another_feature_is_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When one feature is on and another is off, adapt() must skip the disabled
    adapter's applies()/__call__() and only invoke the enabled adapter."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    seen: list[str] = []

    class _DisabledAdapter:
        name = "disabled_one"
        feature = "lever_off"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            seen.append("disabled.applies")
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            seen.append("disabled.call")
            return kit_adapt.Adapted(adapter=self.name)

    class _EnabledAdapter:
        name = "enabled_one"
        feature = "lever_on"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            seen.append("enabled.applies")
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            seen.append("enabled.call")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("lever_off", "lever_on"))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_DisabledAdapter(), _EnabledAdapter()))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_LEVER_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_LEVER_ON", "1")

    async def fake_validate(*_args: Any) -> int:
        return 1

    ctx = kit_adapt.AdaptContext(
        job=_job(),
        source=source,
        authoring=authoring,
        exc=RuntimeValidationError("environment", "failed"),
        diagnostics=(_diagnostic("unsupported_source_construct"),),
        validate=fake_validate,
        headroom=lambda: 60.0,
    )
    adapted = asyncio.run(kit_adapt.adapt(ctx))
    assert adapted == kit_adapt.Adapted(adapter="enabled_one")
    assert seen == ["enabled.applies", "enabled.call"]


def test_signature_masks_digits_before_200_char_truncation(tmp_path: Path) -> None:
    """Messages over 200 chars differing only in digit width (e.g. port 5432 vs 15432)
    must produce identical signatures."""

    class _Adapter:
        name = "sig_demo"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            return None

    async def fake_validate(*_args: Any) -> int:
        return 1

    tail = "x" * 220
    msg_a = f"connection refused on port 5432 while starting service: {tail}"
    msg_b = f"connection refused on port 15432 while starting service: {tail}"
    assert len(msg_a) > 200 and len(msg_b) > 200

    ctx_a = kit_adapt.AdaptContext(
        job=_job(),
        source=tmp_path,
        authoring=tmp_path,
        exc=RuntimeValidationError("runtime", msg_a),
        diagnostics=(_diagnostic("process_dependency_timeout"),),
        validate=fake_validate,
        headroom=lambda: 60.0,
    )
    ctx_b = kit_adapt.AdaptContext(
        job=_job(),
        source=tmp_path,
        authoring=tmp_path,
        exc=RuntimeValidationError("runtime", msg_b),
        diagnostics=(_diagnostic("process_dependency_timeout"),),
        validate=fake_validate,
        headroom=lambda: 60.0,
    )
    adapter = _Adapter()
    assert kit_adapt.signature(adapter, ctx_a) == kit_adapt.signature(adapter, ctx_b)


def _csrf_chat_setup_diagnostic() -> HarnessDiagnostic:
    """Exact diagnostic shape emitted on Django CSRF 403 (`is_chat_setup_investigation`)."""
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.repair_controller import is_chat_setup_investigation

    diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="credential_missing",
        message="403 Forbidden: CSRF verification failed",
    )
    assert diag.owner is RepairOwner.SOURCE
    assert is_chat_setup_investigation((diag,))
    return diag


@pytest.mark.parametrize(
    "make_diagnostic",
    [_csrf_chat_setup_diagnostic, lambda: _diagnostic("foreign_key_missing")],
    ids=["chat_setup_investigation_csrf_403", "authoring_patch_environment"],
)
def test_failed_model_repair_invokes_kit_adapt_and_certifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_diagnostic: Any,
) -> None:
    """When repair_controller chooses PATCH_ENVIRONMENT and model repair fails (status=1),
    kit_adapt.adapt() must run before aborting; if an adapter adapts, validation retries and
    certifies while keeping the failed model-repair result truthful in repair history."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    adapter_calls = 0

    class _ObserveAdapter:
        name = "observe_request_shape"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapter_calls
            adapter_calls += 1
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"answers": {"csrf": "cookie"}}\n', encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_ObserveAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0
    repair_calls = 0

    async def fake_validate(_job_arg: Any, _src: Path, auth: Path) -> int:
        nonlocal validate_calls
        validate_calls += 1
        if not (auth / "generic-harness" / "observed.json").is_file():
            raise RuntimeValidationError(
                "environment",
                "403 Forbidden: CSRF verification failed",
                diagnostics=(make_diagnostic(),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        nonlocal repair_calls
        repair_calls += 1
        return 1

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
        )
    )

    assert repair_calls == 1
    assert adapter_calls == 1
    assert validate_calls == 2
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]
    assert len(controller.history.results) == 1
    assert controller.history.results[0].outcome is RepairOutcome.FAILED
    assert (
        controller.history.decisions[1].candidate_hash
        != controller.history.decisions[0].candidate_hash
    )


def test_repair_exception_invokes_kit_adapt_and_preserves_chaining_when_unadapted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When model repair raises an exception, kit_adapt.adapt() runs after recording
    RepairOutcome.FAILED; if adapted, validation retries and certifies; if unadapted,
    the original RuntimeValidationError raises with `__cause__ is None`."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    should_adapt = True
    adapter_calls = 0

    class _Adapter:
        name = "recover_after_crash"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return should_adapt

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapter_calls
            adapter_calls += 1
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"recovered": true}\n', encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    original = RuntimeValidationError(
        "environment",
        "403 Forbidden: CSRF verification failed",
        diagnostics=(_csrf_chat_setup_diagnostic(),),
    )

    async def fake_validate(_job_arg: Any, _src: Path, auth: Path) -> int:
        if not (auth / "generic-harness" / "observed.json").is_file():
            raise original
        return 1

    async def crashing_repair(*_args: Any) -> int:
        raise RuntimeError("model session crashed")

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=crashing_repair,
            controller=controller,
        )
    )
    assert adapter_calls == 1
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]
    assert controller.history.results[0].outcome is RepairOutcome.FAILED

    # Now verify unadapted exception path preserves `raise exc from None`.
    should_adapt = False
    authoring2 = tmp_path / "authoring2"
    authoring2.mkdir()
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring2,
                validate=fake_validate,
                repair=crashing_repair,
                controller=RepairController(),
            )
        )
    assert exc_info.value is original
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_successful_model_repair_does_not_call_kit_adapt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When model repair succeeds (status=0), kit_adapt.adapt() must never be called."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _NeverAdapter:
        name = "never_on_success"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            pytest.fail("adapter must not be checked when model repair succeeds")

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            pytest.fail("adapter must not run when model repair succeeds")

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_NeverAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    async def fake_validate(_job_arg: Any, _src: Path, auth: Path) -> int:
        if not (auth / "contract.json").is_file():
            raise RuntimeValidationError(
                "environment",
                "missing seed fix",
                diagnostics=(_diagnostic("foreign_key_missing"),),
            )
        return 1

    async def fake_repair(*_args: Any) -> int:
        (authoring / "contract.json").write_text('{"fixed": true}\n', encoding="utf-8")
        return 0

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
        )
    )
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]
    assert controller.history.results[0].outcome is RepairOutcome.APPLIED
    assert not (authoring / kit_adapt.LEDGER).exists()


def test_failed_model_repair_with_features_off_raises_without_kit_adapt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With features OFF, failed model repair raises the identical original exception
    with zero adapter calls, zero extra hashing, and zero kit-adapt log lines."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _Adapter:
        name = "demo_adapter"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            pytest.fail("applies must not run when features are off")

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            pytest.fail("adapter must not run when features are off")

    hash_calls = 0
    real_hash = arv._generic_candidate_hash

    def _counting_hash(src: Path, auth: Path) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return real_hash(src, auth)

    monkeypatch.setattr(arv, "_generic_candidate_hash", _counting_hash)
    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_Adapter(),))
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_DEMO_LEVER", raising=False)

    original = RuntimeValidationError(
        "environment",
        "403 Forbidden: CSRF verification failed",
        diagnostics=(_csrf_chat_setup_diagnostic(),),
    )

    async def fake_validate(*_args: Any) -> int:
        raise original

    async def fake_repair(*_args: Any) -> int:
        return 1

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert exc_info.value is original
    # 3 baseline hashes: loop entry, before_repair_hash, after_hash after repair (0 kit-adapt hashes).
    assert hash_calls == 3
    assert "kit adaptation" not in capsys.readouterr().out
    assert not (authoring / kit_adapt.LEDGER).exists()


def test_failed_model_repair_kit_adapt_noop_and_deadline_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the failed-repair path, a no-op adapter or post-adaptation deadline exhaustion
    must fall through / raise without re-validating."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    now = 1000.0
    monkeypatch.setattr(arv, "_wall_clock", lambda: now)

    class _NoOpAdapter:
        name = "noop_after_repair"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_NoOpAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0

    async def fake_validate(*_args: Any) -> int:
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError(
            "environment",
            "403 Forbidden: CSRF verification failed",
            diagnostics=(_csrf_chat_setup_diagnostic(),),
        )

    async def fake_repair(*_args: Any) -> int:
        return 1

    with pytest.raises(RuntimeValidationError, match="CSRF verification failed"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )
    assert validate_calls == 1

    # Post-adaptation deadline exhaustion also stops without a second validation pass.
    authoring2 = tmp_path / "authoring2"
    authoring2.mkdir()
    validate_calls = 0

    class _SlowAdapter:
        name = "slow_after_repair"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal now
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"slow": true}\n', encoding="utf-8")
            now += 10_000.0
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_SlowAdapter(),))
    with pytest.raises(RuntimeValidationError, match="CSRF verification failed"):
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring2,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
                deadline_at=now + 1000.0,
            )
        )
    assert validate_calls == 1


@pytest.mark.parametrize("fail_mode", ["status_nonzero", "exception"])
def test_failed_repair_that_modified_candidate_skips_kit_adapt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_mode: str,
) -> None:
    """If a failed model repair left partial/uncertified edits in authoring, kit_adapt
    must NOT run and promote those uncertified edits into the next validation pass."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    class _NeverAdapter:
        name = "must_not_promote_dirty_repair"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            pytest.fail("adapter must not run when failed repair modified authoring")

        async def __call__(
            self, _ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            pytest.fail("adapter must not run when failed repair modified authoring")

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_NeverAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0
    original = RuntimeValidationError(
        "environment",
        "403 Forbidden: CSRF verification failed",
        diagnostics=(_csrf_chat_setup_diagnostic(),),
    )

    async def fake_validate(*_args: Any) -> int:
        nonlocal validate_calls
        validate_calls += 1
        raise original

    async def dirty_repair(*_args: Any) -> int:
        # Simulate partial/uncertified edit left behind before failure.
        (authoring / "contract.json").write_text(
            '{"uncertified_edit": true}\n', encoding="utf-8"
        )
        if fail_mode == "exception":
            raise RuntimeError("repair crashed after writing partial edit")
        return 1

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(),
                source,
                authoring,
                validate=fake_validate,
                repair=dirty_repair,
                controller=RepairController(),
            )
        )

    assert exc_info.value is original
    assert validate_calls == 1
    assert "failed repair left the candidate modified" in capsys.readouterr().out
    assert not (authoring / kit_adapt.LEDGER).exists()


@pytest.mark.parametrize("fail_mode", ["status_nonzero", "exception"])
def test_failed_repair_updating_cost_and_bookkeeping_files_still_runs_kit_adapt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_mode: str,
) -> None:
    """Every live LLM turn updates authoring/cost.json and harness-events.jsonl (and may
    touch .futureagi-* / failure.json bookkeeping files). Those non-candidate files must
    not change _generic_candidate_hash, so kit_adapt.adapt() still runs after a failed
    repair that made zero candidate edits."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (authoring / "contract.json").write_text('{"agent": "django"}\n', encoding="utf-8")
    (authoring / "cost.json").write_text('{"total_usd": 0.01}\n', encoding="utf-8")

    before = _generic_candidate_hash(source, authoring)

    adapter_calls = 0

    class _ObserveAdapter:
        name = "observe_request_shape"
        feature = "demo_lever"
        requires_isolation = False

        def applies(self, _ctx: kit_adapt.AdaptContext) -> bool:
            return True

        async def __call__(
            self, ctx: kit_adapt.AdaptContext
        ) -> kit_adapt.Adapted | None:
            nonlocal adapter_calls
            adapter_calls += 1
            out = ctx.authoring / "generic-harness" / "observed.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('{"answers": {"csrf": "cookie"}}\n', encoding="utf-8")
            return kit_adapt.Adapted(adapter=self.name)

    monkeypatch.setattr(features, "FEATURES", ("demo_lever",))
    monkeypatch.setattr(kit_adapt, "ADAPTERS", (_ObserveAdapter(),))
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_DEMO_LEVER", "1")

    validate_calls = 0

    async def fake_validate(_job_arg: Any, _src: Path, auth: Path) -> int:
        nonlocal validate_calls
        validate_calls += 1
        if not (auth / "generic-harness" / "observed.json").is_file():
            raise RuntimeValidationError(
                "environment",
                "403 Forbidden: CSRF verification failed",
                diagnostics=(_csrf_chat_setup_diagnostic(),),
            )
        return 1

    async def bookkeeping_only_repair(*_args: Any) -> int:
        # Simulate spend.journal_to, EventOutbox, failure.json, and .futureagi-* markers
        # updated during a live LLM repair turn that made zero candidate edits.
        (authoring / "cost.json").write_text('{"total_usd": 0.42}\n', encoding="utf-8")
        (authoring / "harness-events.jsonl").write_text(
            '{"event_type": "model_turn"}\n', encoding="utf-8"
        )
        (authoring / ".futureagi-nudge-result.json").write_text(
            '{"ok": false}\n', encoding="utf-8"
        )
        (authoring / "failure.json").write_text(
            '{"code": "credential_missing"}\n', encoding="utf-8"
        )
        assert _generic_candidate_hash(source, authoring) == before
        if fail_mode == "exception":
            raise RuntimeError("model session timed out after updating cost.json")
        return 1

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(),
            source,
            authoring,
            validate=fake_validate,
            repair=bookkeeping_only_repair,
            controller=controller,
        )
    )

    assert adapter_calls == 1
    assert validate_calls == 2
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]
    assert controller.history.results[0].outcome is RepairOutcome.FAILED


def test_ask_decision_runs_adapters_before_writing_question_and_adopts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ALK-6, ASK is in _KIT_TERMINAL: adapters run before input_requests.write_request."""
    from fi.alk.harness import input_requests
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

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
    events: list[str] = []

    def fail_write_request(req: Any, **_kwargs: Any) -> None:
        events.append(f"write_request:{req.question_id}")
        pytest.fail("write_request must not be called when adapter resolves ASK")

    monkeypatch.setattr(input_requests, "write_request", fail_write_request)
    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_OBSERVE_LAUNCH", "1")

    async def fake_validate(job: Any, _src: Path, auth: Path) -> int:
        choice = input_requests.InputPolicy.from_job(
            job, authoring=auth
        ).entrypoint_choice()
        events.append(f"validate:{choice}")
        if choice == "server.py":
            return 1
        raise RuntimeValidationError(
            "environment",
            "generated_runtime_entrypoint_ambiguous: multiple entrypoints",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
            reason=reason,
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    job = SimpleNamespace(
        metadata={
            "generic_harness_v1": True,
            "input_requests": {"version": 1, "warm_seconds": 60},
            "alk_features": {"observe_launch": True},
        },
        scenario_count=1,
    )
    controller = RepairController()
    outcome = asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=fake_repair,
            controller=controller,
        )
    )
    assert outcome is not None
    assert events == [
        "validate:None",
        "validate:main_cli.py",
        "validate:server.py",
        "validate:server.py",
    ]
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.ASK,
        RepairAction.CERTIFY,
    ]
    # Adapted ASK released its reserved question slot so user's question budget is untouched.
    assert controller.input_policy is not None
    assert controller.input_policy.asked == set()


def test_ask_decision_narrows_options_when_multiple_entrypoint_candidates_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When >=2 candidates pass in ObserveEntrypointAdapter, ALK-2 writes only narrowed options."""
    from fi.alk.harness import input_requests
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    for name in ("cli.py", "api_a.py", "api_b.py"):
        (source / name).write_text("print('ok')\n", encoding="utf-8")

    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("cli.py", "api_a.py", "api_b.py"),
    )
    written_requests: list[input_requests.InputRequest] = []

    def capture_write_request(req: input_requests.InputRequest, **_kwargs: Any) -> None:
        written_requests.append(req)

    async def fake_await_answer(
        req: input_requests.InputRequest, **_kwargs: Any
    ) -> input_requests.InputAnswer:
        raise input_requests.AwaitingInput(req)

    monkeypatch.setattr(input_requests, "write_request", capture_write_request)
    monkeypatch.setattr(input_requests, "await_answer", fake_await_answer)
    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_OBSERVE_LAUNCH", "1")

    async def fake_validate(job: Any, _src: Path, auth: Path) -> int:
        choice = input_requests.InputPolicy.from_job(
            job, authoring=auth
        ).entrypoint_choice()
        if choice in {"api_a.py", "api_b.py"}:
            return 1
        raise RuntimeValidationError(
            "environment",
            "generated_runtime_entrypoint_ambiguous: multiple entrypoints",
            diagnostics=(_diagnostic("unsupported_source_construct"),),
            reason=reason,
        )

    async def fake_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run")

    job = SimpleNamespace(
        metadata={
            "generic_harness_v1": True,
            "input_requests": {"version": 1, "warm_seconds": 60},
            "alk_features": {"observe_launch": True},
        },
        scenario_count=1,
    )
    with pytest.raises(input_requests.AwaitingInput) as exc_info:
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=fake_validate,
                repair=fake_repair,
                controller=RepairController(),
            )
        )

    assert len(written_requests) == 1
    assert written_requests[0].options == ("api_a.py", "api_b.py")
    assert exc_info.value.request.options == ("api_a.py", "api_b.py")
