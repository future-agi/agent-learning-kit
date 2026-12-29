"""Regression tests for SOURCE_SCHEMA_UNSUPPORTED fallback diagnostic and LiveSchemaAdapter trigger."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import kit_adapt
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    early_readiness_refusal,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import (
    AlembicSchemaUnsupported,
    BundleAuthorError,
    _generic_postgres_seed_artifacts,
)
from fi.alk.harness.diagnostics import HarnessDiagnostic, RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode, reason_of
from fi.alk.harness.job import FailureDomain, HarnessJob, HarnessStage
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


def _write_world_ir(authoring: Path) -> None:
    world_dir = authoring / "generic-harness"
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "world-ir.json").write_text(
        json.dumps({"tables": []}), encoding="utf-8"
    )


def _compose_initdb_repo(source: Path, *, subfolder: str = "") -> None:
    base = source / subfolder if subfolder else source
    (base / "initdb").mkdir(parents=True, exist_ok=True)
    (base / "initdb" / "schema.sql").write_text(
        "CREATE TABLE public.orders (id integer PRIMARY KEY);\n",
        encoding="utf-8",
    )
    (base / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n"
        "    volumes:\n"
        "      - ./initdb:/docker-entrypoint-initdb.d:ro\n"
        "  app:\n"
        "    build: .\n"
        "    depends_on:\n"
        "      - db\n",
        encoding="utf-8",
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


def test_fallback_diagnostic_respects_explicit_source_schema_unsupported_reason() -> (
    None
):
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


@pytest.mark.parametrize(
    "error_message",
    [
        "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
        "AlembicSchemaUnsupported: source_schema_alembic_unsupported: migrations/versions/0001_initial.py:12: unsupported expression",
    ],
)
def test_real_live_schema_adapter_runs_on_attempt_1_without_repair_loops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_message: str,
) -> None:
    """Exercise the real LiveSchemaAdapter and live.capture without replacing live.capture."""
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    if importlib.util.find_spec("psycopg") is None:
        monkeypatch.setitem(
            sys.modules,
            "psycopg",
            types.SimpleNamespace(conninfo=None, sql=None),
        )

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "app.py").write_text("print('agent')\n", encoding="utf-8")
    (authoring / "contract.json").write_text(
        json.dumps({"data_store": {"kind": "postgresql"}}), encoding="utf-8"
    )

    validate_calls = 0
    repair_calls = 0

    async def _validate(*_args: Any) -> Any:
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError("runtime", error_message)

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
    assert [d.action for d in controller.history.decisions] == [RepairAction.REJECT]
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.SOURCE_SCHEMA_UNSUPPORTED
    resolved = reason_of(exc_info.value)
    assert resolved is not None
    assert resolved.code is ReasonCode.SOURCE_SCHEMA_UNSUPPORTED

    ledger = json.loads((authoring / kit_adapt.LEDGER).read_text(encoding="utf-8"))
    assert len(ledger["attempts"]) == 1
    assert ledger["attempts"][0]["adapter"] == "live_schema"
    assert ledger["attempts"][0]["outcome"] == "none"
    assert "kit adaptation: live_schema skipped - no_plan" in capsys.readouterr().out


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


def test_compose_mounted_init_sql_with_native_first_contract_stays_repairable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native first contract missing a schema that an unselected Compose file mounts stays
    repairable so runtime repair can switch to Compose and build."""
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    _compose_initdb_repo(source)
    _write_world_ir(authoring)

    native_contract: dict[str, Any] = {
        "data_store": {"kind": "postgresql"},
        "runtime": {"execution": "native", "command": ["python", "app.py"]},
    }
    compose_contract: dict[str, Any] = {
        "data_store": {"kind": "postgresql"},
        "runtime": {
            "execution": "compose",
            "compose_file": "docker-compose.yml",
            "service": "app",
        },
    }
    contract_path = authoring / "contract.json"
    contract_path.write_text(json.dumps(native_contract), encoding="utf-8")

    # Direct seed-artifact check: native contract raises repairable diagnostic.
    with pytest.raises(BundleAuthorError) as seed_exc:
        _generic_postgres_seed_artifacts(
            authoring,
            tmp_path / "staging-native",
            source=source,
            contract=native_contract,
            prefix="",
            job=_job({"live_schema": False}),
        )
    assert len(seed_exc.value.diagnostics) == 1
    assert seed_exc.value.diagnostics[0].code == "generated_runtime_plan_invalid"
    assert seed_exc.value.diagnostics[0].owner is RepairOwner.AUTHORING

    wrapped = RuntimeValidationError(
        "runtime",
        f"BundleAuthorError: {seed_exc.value}",
        diagnostics=seed_exc.value.diagnostics,
        reason=reason_of(seed_exc.value),
    )
    assert (
        early_readiness_refusal(
            wrapped,
            job=_job({"live_schema": False}),
            source=source,
            authoring=authoring,
        )
        is None
    )

    # Full validate_and_repair loop: attempt 1 repairs to Compose, attempt 2 succeeds.
    validate_calls = 0
    repair_calls = 0

    async def _validate(_job_arg: Any, src: Path, auth: Path) -> int:
        nonlocal validate_calls
        validate_calls += 1
        current = json.loads((auth / "contract.json").read_text(encoding="utf-8"))
        staging = tmp_path / f"staging-{validate_calls}"
        (staging / "seed").mkdir(parents=True, exist_ok=True)
        try:
            _generic_postgres_seed_artifacts(
                auth,
                staging,
                source=src,
                contract=current,
                prefix="",
                job=_job_arg,
            )
        except BundleAuthorError as err:
            raise RuntimeValidationError(
                "runtime",
                f"BundleAuthorError: {err}",
                diagnostics=err.diagnostics,
                reason=reason_of(err),
            ) from err
        return 1

    async def _repair(_phase: str, _guidance: str) -> int:
        nonlocal repair_calls
        repair_calls += 1
        contract_path.write_text(json.dumps(compose_contract), encoding="utf-8")
        return 0

    controller = RepairController()
    outcome = asyncio.run(
        validate_and_repair(
            _job({"live_schema": False}),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            controller=controller,
        )
    )
    assert isinstance(outcome, dict)
    assert validate_calls == 2
    assert repair_calls == 1
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]
    assert "CREATE TABLE public.orders" in (
        tmp_path / "staging-2" / "seed" / "source-schema.sql"
    ).read_text(encoding="utf-8")


def test_alembic_unsupported_stays_terminal_even_with_unselected_compose_file(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    _compose_initdb_repo(source)
    _write_world_ir(authoring)

    versions = source / "alembic" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / "0001_initial.py").write_text(
        "revision = '0001'\n"
        "down_revision = None\n"
        "def upgrade():\n"
        "    op.execute(dynamic_sql())\n",
        encoding="utf-8",
    )

    native_contract: dict[str, Any] = {
        "data_store": {"kind": "postgresql"},
        "runtime": {"execution": "native", "command": ["python", "app.py"]},
    }
    (authoring / "contract.json").write_text(
        json.dumps(native_contract), encoding="utf-8"
    )

    with pytest.raises(AlembicSchemaUnsupported) as exc_info:
        _generic_postgres_seed_artifacts(
            authoring,
            tmp_path / "staging",
            source=source,
            contract=native_contract,
            prefix="",
            job=_job({"live_schema": False}),
        )
    assert exc_info.value.diagnostics == ()
    diag = _fallback_diagnostic(
        RuntimeValidationError(
            "runtime", f"AlembicSchemaUnsupported: {exc_info.value}"
        ),
        authoring=authoring,
    )
    assert diag.code == "unsupported_source_construct"
    assert diag.owner is RepairOwner.UNSUPPORTED


def test_sibling_subfolder_compose_does_not_mark_schema_miss_repairable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    (source / "agents" / "target").mkdir(parents=True)
    _compose_initdb_repo(source, subfolder="agents/sibling")
    _write_world_ir(authoring)

    native_contract: dict[str, Any] = {
        "data_store": {"kind": "postgresql"},
        "runtime": {
            "execution": "native",
            "source_subfolder": "agents/target",
            "workdir": "agents/target",
            "command": ["python", "app.py"],
        },
    }
    (authoring / "contract.json").write_text(
        json.dumps(native_contract), encoding="utf-8"
    )

    with pytest.raises(BundleAuthorError) as exc_info:
        _generic_postgres_seed_artifacts(
            authoring,
            tmp_path / "staging",
            source=source,
            contract=native_contract,
            prefix="",
            job=_job({"live_schema": False}),
        )
    assert exc_info.value.diagnostics == ()


def test_vendor_and_symlinked_compose_files_do_not_mark_schema_miss_repairable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    _compose_initdb_repo(source, subfolder="node_modules/pkg")
    outside = tmp_path / "outside"
    _compose_initdb_repo(outside)
    (source / "docker-compose.yml").symlink_to(outside / "docker-compose.yml")
    _write_world_ir(authoring)

    native_contract: dict[str, Any] = {
        "data_store": {"kind": "postgresql"},
        "runtime": {"execution": "native", "command": ["python", "app.py"]},
    }
    (authoring / "contract.json").write_text(
        json.dumps(native_contract), encoding="utf-8"
    )

    with pytest.raises(BundleAuthorError) as exc_info:
        _generic_postgres_seed_artifacts(
            authoring,
            tmp_path / "staging",
            source=source,
            contract=native_contract,
            prefix="",
            job=_job({"live_schema": False}),
        )
    assert exc_info.value.diagnostics == ()


def test_undeclared_sqlite_world_keeps_storage_declaration_priority_over_compose(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    _compose_initdb_repo(source)
    authoring.mkdir(parents=True)
    (authoring / "world.sqlite").touch()

    contract: dict[str, Any] = {
        "data_store": None,
        "runtime": {"execution": "native", "command": ["python", "app.py"]},
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    with pytest.raises(BundleAuthorError) as exc_info:
        _generic_postgres_seed_artifacts(
            authoring,
            tmp_path / "staging",
            source=source,
            contract=contract,
            prefix="",
            job=_job({"live_schema": False}),
        )
    assert exc_info.value.diagnostics == ()
    diag = _fallback_diagnostic(
        RuntimeValidationError("runtime", f"BundleAuthorError: {exc_info.value}"),
        authoring=authoring,
    )
    assert diag.code == "generated_storage_declaration_missing"
    assert diag.owner is RepairOwner.AUTHORING


def test_early_readiness_refusal_defers_only_when_adapter_applies_and_gates_on_reason(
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

    trigger_exc = RuntimeValidationError(
        "runtime",
        "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
    )
    # Real LiveSchemaAdapter applies when live_schema is enabled: defer.
    assert (
        early_readiness_refusal(
            trigger_exc,
            job=_job({"live_schema": True}),
            source=source,
            authoring=authoring,
        )
        is None
    )

    # When live_schema is off, no adapter applies: refuse with source_schema_unsupported.
    off_failure = early_readiness_refusal(
        trigger_exc,
        job=_job({"live_schema": False}),
        source=source,
        authoring=authoring,
    )
    assert off_failure is not None
    assert off_failure.code == ReasonCode.SOURCE_SCHEMA_UNSUPPORTED.value
    assert off_failure.domain is FailureDomain.ENVIRONMENT
    assert off_failure.retryable is False

    # Same ReasonCode, but message does not match LiveSchemaAdapter.TRIGGERS:
    # must NOT defer even when live_schema feature is enabled.
    non_trigger_exc = RuntimeValidationError(
        "runtime",
        "source_schema_unsupported: database schema cannot be extracted statically",
    )
    non_trigger_failure = early_readiness_refusal(
        non_trigger_exc,
        job=_job({"live_schema": True}),
        source=source,
        authoring=authoring,
    )
    assert non_trigger_failure is not None
    assert non_trigger_failure.code == ReasonCode.SOURCE_SCHEMA_UNSUPPORTED.value
    assert non_trigger_failure.domain is FailureDomain.ENVIRONMENT
    assert non_trigger_failure.retryable is False

    # Deferral is gated on reason code alone, not on diagnostic code unsupported_source_construct.
    other_diag_exc = RuntimeValidationError(
        "runtime",
        "BundleAuthorError: generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="runtime_validation",
                code="adopted_state_not_hosted",
                message="custom unsupported diagnostic",
            ),
        ),
    )
    assert (
        early_readiness_refusal(
            other_diag_exc,
            job=_job({"live_schema": True}),
            source=source,
            authoring=authoring,
        )
        is None
    )
