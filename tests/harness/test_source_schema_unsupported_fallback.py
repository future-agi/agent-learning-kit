"""Regression tests for SOURCE_SCHEMA_UNSUPPORTED fallback diagnostic and LiveSchemaAdapter trigger."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    early_readiness_refusal,
    validate_and_repair,
)
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode, reason_of
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.repair_controller import RepairAction, RepairController
from fi.alk.harness.source_schema import live
from fi.alk.harness.source_schema.live import (
    CAPTURED,
    CAPTURED_META,
    CaptureResult,
    MigrationTool,
)


def _job(alk_features: dict[str, bool] | None = None) -> HarnessJob:
    metadata: dict[str, Any] = {"generic_harness_v1": True}
    if alk_features is not None:
        metadata["alk_features"] = alk_features
    return HarnessJob.model_validate(
        {
            "job_id": "job-source-schema",
            "run_id": "run-source-schema",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-schema"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": metadata,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


@pytest.mark.parametrize(
    ("phase", "message"),
    [
        (
            "runtime",
            "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
        ),
        (
            "runtime",
            "BundleAuthorError: generic_pipeline_source_schema_required: canonical World IR requires source-owned schema metadata",
        ),
        (
            "runtime",
            "BundleAuthorError: source_schema_alembic_unsupported: custom TypeDecorator",
        ),
        (
            "environment",
            "AlembicSchemaUnsupported: source_schema_alembic_unsupported: migrations/versions/0001_initial.py:35: unsupported expression",
        ),
        (
            "runtime",
            "source_schema_unsupported: database schema cannot be extracted statically",
        ),
    ],
)
def test_fallback_diagnostic_maps_source_schema_unsupported_to_unsupported_owner(
    tmp_path: Path, phase: str, message: str
) -> None:
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps({"data_store": {"kind": "postgresql"}}), encoding="utf-8"
    )

    diag = _fallback_diagnostic(
        RuntimeValidationError(phase, message),
        authoring=authoring,
    )
    assert diag.code == "unsupported_source_construct"
    assert diag.owner is RepairOwner.UNSUPPORTED


def test_fallback_diagnostic_preserves_missing_storage_declaration_for_sqlite_world(
    tmp_path: Path,
) -> None:
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "world.sqlite").touch()
    (authoring / "contract.json").write_text(
        json.dumps({"data_store": None}), encoding="utf-8"
    )

    diag = _fallback_diagnostic(
        RuntimeValidationError(
            "runtime",
            "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
        ),
        authoring=authoring,
    )
    assert diag.code == "generated_storage_declaration_missing"
    assert diag.owner is RepairOwner.AUTHORING


def test_fallback_diagnostic_respects_explicit_source_schema_unsupported_reason() -> None:
    exc = RuntimeValidationError(
        "runtime",
        "static schema extraction failed",
        reason=FailureReason(
            code=ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
            owner=RepairOwner.UNSUPPORTED,
        ),
    )
    diag = _fallback_diagnostic(exc)
    assert diag.code == "unsupported_source_construct"
    assert diag.owner is RepairOwner.UNSUPPORTED


def test_source_schema_unsupported_skips_repair_loops_and_invokes_live_schema_on_attempt_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps({"data_store": {"kind": "postgresql"}}), encoding="utf-8"
    )

    capture_calls = 0

    def _no_plan_capture(**_kwargs: Any) -> CaptureResult:
        nonlocal capture_calls
        capture_calls += 1
        return CaptureResult("skipped", None, "no_plan")

    monkeypatch.setattr(live, "capture", _no_plan_capture)

    validate_calls = 0
    repair_calls = 0

    async def _validate(*_args: Any) -> Any:
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError(
            "runtime",
            "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
        )

    async def _repair(*_args: Any) -> int:
        nonlocal repair_calls
        repair_calls += 1
        return 0

    controller = RepairController()
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job({"live_schema": True}),
                source,
                authoring,
                validate=_validate,
                repair=_repair,
                controller=controller,
            )
        )

    assert validate_calls == 1
    assert repair_calls == 0
    assert capture_calls == 1
    assert [d.action for d in controller.history.decisions] == [RepairAction.REJECT]
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.SOURCE_SCHEMA_UNSUPPORTED
    resolved = reason_of(exc_info.value)
    assert resolved is not None
    assert resolved.code is ReasonCode.SOURCE_SCHEMA_UNSUPPORTED


def test_source_schema_unsupported_triggers_live_schema_recovery_without_repair_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps({"data_store": {"kind": "postgresql"}}), encoding="utf-8"
    )

    def _succeeding_capture(**kwargs: Any) -> CaptureResult:
        auth: Path = kwargs["authoring"]
        (auth / CAPTURED).parent.mkdir(parents=True, exist_ok=True)
        (auth / CAPTURED).write_text(
            "CREATE TABLE public.orders (id integer PRIMARY KEY);\n", encoding="utf-8"
        )
        (auth / CAPTURED_META).write_text('{"schema_version": 1}\n', encoding="utf-8")
        return CaptureResult("captured", MigrationTool.ALEMBIC, "ok")

    monkeypatch.setattr(live, "capture", _succeeding_capture)

    attempts = 0

    async def _validate(*_args: Any) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeValidationError(
                "runtime",
                "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
            )
        return 1

    async def _forbid_repair(*_args: Any) -> int:
        pytest.fail("model repair must not run before LiveSchemaAdapter")

    outcome = asyncio.run(
        validate_and_repair(
            _job({"live_schema": True}),
            source,
            authoring,
            validate=_validate,
            repair=_forbid_repair,
            controller=RepairController(),
        )
    )
    assert isinstance(outcome, dict)
    assert attempts == 2


def test_early_readiness_refusal_defers_when_live_schema_adapter_is_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps({"data_store": {"kind": "postgresql"}}), encoding="utf-8"
    )
    exc = RuntimeValidationError(
        "runtime",
        "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
    )

    # When live_schema is enabled, early background review must NOT abort the build
    # before end-of-build validate_and_repair gets a chance to run LiveSchemaAdapter.
    assert (
        early_readiness_refusal(
            exc,
            job=_job({"live_schema": True}),
            source=source,
            authoring=authoring,
        )
        is None
    )

    # When live_schema is off, no adapter can fix it, so early readiness refuses cleanly.
    failure = early_readiness_refusal(
        exc,
        job=_job({"live_schema": False}),
        source=source,
        authoring=authoring,
    )
    assert failure is not None
    assert failure.code == "source_schema_unsupported"
    assert failure.retryable is False
