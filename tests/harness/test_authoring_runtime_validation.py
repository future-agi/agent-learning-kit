import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness.bundle_author_v2 import world_ir_is_imported
from fi.alk.harness.compile.postgres import compile_postgres
from fi.alk.harness.world_import.sqlite import (
    SQLiteWorldImportError,
    import_sqlite_world,
)
from fi.alk.harness.authoring_runtime_validation import (
    _database_lanes,
    _fallback_diagnostic,
    _make_local_seed_files_readable,
    RuntimeValidationError,
    _setup_check_keys,
    _generic_candidate_hash,
    _stored_in_world,
    _world_isolation_status,
    _write_generic_certificate,
    _write_runtime_evidence,
    validate_and_repair,
    validate_once,
)
from fi.alk.harness.certification import (
    CertificationChecks,
    CheckStatus,
    GenericHarnessArtifactStore,
    RuntimeValidationEvidence,
)
from fi.alk.harness.job import (
    HarnessJob,
    ProviderExecutionMode,
    provider_owns_tool_execution,
)
from fi.alk.harness.bundle_v2 import BundleRuntimeV2, EvidenceSeam, RuntimeKindV2
from fi.alk.harness.diagnostics import DiagnosticLocation, HarnessDiagnostic
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairBudgets,
    RepairController,
    RepairPhase,
)
from fi.alk.harness.repair_patch import (
    RepairPatchOp,
    RepairPatchOperation,
    RepairPatchRejected,
    WorldIRRepairPatch,
)
from fi.alk.harness.runtime_repair import RuntimePlanPatch, _contract_hash
from fi.alk.harness.contract import AgentContract, Runtime
from fi.alk.harness.source_model import (
    LogicalType,
    SourceColumn,
    SourceModel,
    SourceTable,
)
from fi.alk.harness.world.errors import WorldUnavailable, WorldUsageError
from fi.alk.harness.world_ir import (
    WorldIR,
    WorldRow,
    WorldTable,
    WorldValue,
    validate_world_ir,
)


@pytest.mark.parametrize(
    ("connector", "mode"),
    [
        ("retell", ProviderExecutionMode.CONNECT_ONLY),
        ("retell", ProviderExecutionMode.ENVIRONMENT_BACKED),
        ("retell", ProviderExecutionMode.PROVIDER_IMPORT),
        ("retell_chat", ProviderExecutionMode.PROVIDER_IMPORT),
        ("vapi", ProviderExecutionMode.CONNECT_ONLY),
        ("vapi", ProviderExecutionMode.ENVIRONMENT_BACKED),
        ("vapi", ProviderExecutionMode.PROVIDER_IMPORT),
    ],
)
def test_provider_connector_owns_tool_execution(connector, mode) -> None:
    job = SimpleNamespace(agent=SimpleNamespace(connector=connector, mode=mode))

    assert provider_owns_tool_execution(job)


def test_database_lanes_default_to_one_per_cpu(monkeypatch):
    from fi.alk.harness import process_runtime

    monkeypatch.delenv("ALK_VALIDATION_DB_LANES", raising=False)
    monkeypatch.setattr("os.sched_getaffinity", lambda _pid: {0, 1, 2}, raising=False)
    monkeypatch.setattr("os.cpu_count", lambda: 64)
    monkeypatch.setattr(process_runtime, "_cgroup_cpu_quota", lambda: None)
    assert _database_lanes() == 3
    monkeypatch.setenv("ALK_VALIDATION_DB_LANES", "")
    assert _database_lanes() == 3
    monkeypatch.setattr(process_runtime, "_cgroup_cpu_quota", lambda: 2.0)
    assert _database_lanes() == 2
    monkeypatch.setenv("ALK_VALIDATION_DB_LANES", "16")
    assert _database_lanes() == 16
    monkeypatch.setenv("ALK_VALIDATION_DB_LANES", "abc")
    with pytest.raises(ValueError, match="ALK_VALIDATION_DB_LANES"):
        _database_lanes()


def test_local_seed_handoff_opens_only_generated_seed_files(tmp_path):
    bundle = tmp_path / "bundle"
    seed = bundle / "seed"
    seed.mkdir(parents=True)
    sql = seed / "source-schema.sql"
    sql.write_text("select 1;\n")
    secret = bundle / "private.txt"
    secret.write_text("private")
    bundle.chmod(0o700)
    seed.chmod(0o700)
    sql.chmod(0o600)
    secret.chmod(0o600)

    _make_local_seed_files_readable(bundle)

    assert bundle.stat().st_mode & 0o055 == 0o055
    assert seed.stat().st_mode & 0o055 == 0o055
    assert sql.stat().st_mode & 0o044 == 0o044
    assert secret.stat().st_mode & 0o077 == 0


def test_validation_repairs_then_revalidates_and_records_scope(tmp_path):
    calls = []

    async def validate(*args):
        calls.append("validate")
        if len(calls) == 1:
            raise RuntimeValidationError("environment", "foreign key mismatch")
        return 10

    async def repair(phase, guidance):
        assert phase == "environment"
        assert "foreign key mismatch" in guidance
        assert "disable database constraints" in guidance
        calls.append("repair")
        return 0

    asyncio.run(
        validate_and_repair(None, tmp_path, tmp_path, validate=validate, repair=repair)
    )
    assert calls == ["validate", "repair", "validate"]
    proof = json.loads((tmp_path / "runtime-validation.json").read_text())
    assert proof["setup_ready_scenarios"] == 10
    assert proof["reference_tools_proven"] is False


def test_the_whole_repair_guidance_is_masked_against_the_sources_listed_files(tmp_path):
    # A diagnostic's own text can echo process output, not just the process logs.
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("DB_PASSWORD=canary-source-password-7781\nPORT=8080\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    calls = []

    async def validate(*args):
        calls.append("validate")
        if len(calls) == 1:
            error = RuntimeValidationError(
                "environment", "login failed for canary-source-password-7781 on 8080"
            )
            error.process_evidence = "agent.log\nusing canary-source-password-7781\n"
            raise error
        return 10

    seen = []

    async def repair(phase, guidance):
        seen.append(guidance)
        return 0

    asyncio.run(
        validate_and_repair(None, source, authoring, validate=validate, repair=repair)
    )
    assert seen and "canary-source-password-7781" not in seen[0]
    assert "<redacted>" in seen[0]
    assert "8080" in seen[0]


def test_validation_stops_after_two_repairs_without_false_certificate(tmp_path):
    repairs = []

    async def validate(*args):
        raise RuntimeValidationError("scenarios", "bad setup")

    async def repair(*args):
        repairs.append(args)
        return 0

    with pytest.raises(RuntimeValidationError, match="bad setup"):
        asyncio.run(
            validate_and_repair(
                None, tmp_path, tmp_path, validate=validate, repair=repair
            )
        )
    assert len(repairs) == 2
    assert not (tmp_path / "runtime-validation.json").exists()


def test_environment_repairs_do_not_exhaust_scenario_repair_budget(tmp_path):
    failures = iter(["environment", "scenarios", "environment", "scenarios", None])
    repairs = []

    async def validate(*args):
        phase = next(failures)
        if phase:
            raise RuntimeValidationError(phase, "invalid generated data")
        return 10

    async def repair(phase, guidance):
        repairs.append(phase)
        return 0

    asyncio.run(
        validate_and_repair(None, tmp_path, tmp_path, validate=validate, repair=repair)
    )
    assert repairs == ["environment", "scenarios", "environment", "scenarios"]
    assert (
        json.loads((tmp_path / "runtime-validation.json").read_text())["attempts"] == 5
    )


def test_infrastructure_failure_does_not_trigger_data_repair(tmp_path):
    async def validate(*args):
        raise RuntimeValidationError("infrastructure", "CERTIFICATE_VERIFY_FAILED")

    async def repair(*args):
        pytest.fail("Infrastructure trust errors must not rewrite generated data")

    with pytest.raises(RuntimeValidationError, match="CERTIFICATE_VERIFY_FAILED"):
        asyncio.run(
            validate_and_repair(
                None, tmp_path, tmp_path, validate=validate, repair=repair
            )
        )


def test_runtime_validation_error_carries_structured_diagnostics() -> None:
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="required value missing",
    )

    error = RuntimeValidationError(
        "environment", "safe summary", diagnostics=(diagnostic,)
    )

    assert error.diagnostics == (diagnostic,)


@pytest.mark.parametrize("readiness_only", [False, True])
def test_generic_validation_uses_typed_patch_policy_and_persists_history(
    tmp_path,
    readiness_only,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    calls = []
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="missing value",
    )

    async def validate(*args):
        calls.append("validate")
        if len(calls) == 1:
            raise RuntimeValidationError(
                "environment", "invalid", diagnostics=(diagnostic,)
            )
        return 5

    async def repair(phase, guidance):
        assert phase == "environment"
        assert "required_value_missing@world_ir" in guidance
        assert "strategy=request_targeted_data_patch" in guidance
        assert "evidence=missing value" in guidance
        (authoring / "world.sqlite").write_text("changed", encoding="utf-8")
        calls.append("repair")
        return 0

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=validate,
            repair=repair,
            readiness_only=readiness_only,
        )
    )

    assert calls == ["validate", "repair", "validate"]
    history = json.loads(
        (
            authoring
            / "generic-harness"
            / (
                "readiness-repair-history.json"
                if readiness_only
                else "repair-history.json"
            )
        ).read_text()
    )
    assert [item["action"] for item in history["decisions"]] == [
        RepairAction.PATCH_ENVIRONMENT.value,
        RepairAction.CERTIFY.value,
    ]
    if readiness_only:
        assert not (authoring / "runtime-validation.json").exists()
        assert not (authoring / "generic-harness/certification.json").exists()
        return
    proof = json.loads((authoring / "runtime-validation.json").read_text())
    assert proof["generic_harness"] == "v1"
    assert proof["setup_ready_scenarios"] == 5


@pytest.mark.parametrize(
    ("logical_type", "code"),
    [
        (LogicalType.JSON, "value_shape_mismatch"),
        (LogicalType.ARRAY, "array_shape_mismatch"),
    ],
)
def test_a_seed_value_in_the_wrong_shape_is_rewritten_by_authoring_repair(
    tmp_path, logical_type, code
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    model = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="users",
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
                        name="labels",
                        logical_type=logical_type,
                        native_type=logical_type.value,
                        nullable=False,
                        has_default=False,
                        element_type=LogicalType.STRING
                        if logical_type is LogicalType.ARRAY
                        else None,
                    ),
                ),
            ),
        ),
    )
    world = authoring / "world.sqlite"
    with sqlite3.connect(world) as database:
        database.execute("CREATE TABLE users (id TEXT, labels TEXT)")
        database.execute("INSERT INTO users VALUES ('u1', 'blue')")
    calls = []

    async def validate(*args):
        calls.append("validate")
        with sqlite3.connect(world) as database:
            try:
                imported = import_sqlite_world(database, model)
            except SQLiteWorldImportError as error:
                raise RuntimeValidationError(
                    "environment",
                    "invalid",
                    diagnostics=(
                        HarnessDiagnostic.create(
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                            component="world_import",
                            code="array_shape_mismatch"
                            if error.code == "array_value_invalid"
                            else "value_shape_mismatch",
                            message=f"reason={error.code},expected="
                            f"{error.logical_type.value},sqlite_type={error.sqlite_type}",
                            location=DiagnosticLocation(
                                table=error.table, column=error.column
                            ),
                        ),
                    ),
                ) from error
        row = imported.world.tables[0].rows[0]
        assert row.values["labels"].value == ["blue"]
        return 1

    async def repair(phase, guidance):
        calls.append("repair")
        assert phase == "environment"
        assert f"{code}@world_import" in guidance
        assert "strategy=author_value_in_declared_shape" in guidance
        assert '"column":"labels"' in guidance
        assert '"table":"users"' in guidance
        assert f"expected={logical_type.value},sqlite_type=str" in guidance
        with sqlite3.connect(world) as database:
            database.execute(
                "UPDATE users SET labels = ? WHERE id = 'u1'",
                ('["blue"]',),
            )
        return 0

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    asyncio.run(
        validate_and_repair(job, source, authoring, validate=validate, repair=repair)
    )

    assert calls == ["validate", "repair", "validate"]
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text()
    )
    assert [item["action"] for item in history["decisions"]] == [
        RepairAction.PATCH_ENVIRONMENT.value,
        RepairAction.CERTIFY.value,
    ]


def test_generic_repair_without_typed_patch_keeps_validation_failure(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import repair_authoring

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    artifacts = authoring / "generic-harness"
    source.mkdir()
    artifacts.mkdir(parents=True)
    (source / "agent.py").write_text("agent", encoding="utf-8")
    (artifacts / "source-model.json").write_text("source", encoding="utf-8")
    (artifacts / "world-ir.json").write_text("world", encoding="utf-8")
    monkeypatch.setattr(
        GenericHarnessArtifactStore, "read_source_model", lambda self: object()
    )
    monkeypatch.setattr(
        GenericHarnessArtifactStore, "read_world_ir", lambda self: object()
    )

    async def no_patch(*args, **kwargs):
        raise repair_authoring.RepairPatchNotSubmittedError("no patch submitted")

    monkeypatch.setattr(repair_authoring, "request_world_ir_patch", no_patch)
    calls = []

    async def validate(*args):
        calls.append("validate")
        raise RuntimeValidationError(
            "environment", "Source data invariant review did not finish; not certified"
        )

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    with pytest.raises(RuntimeValidationError, match="Source data invariant review"):
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert calls == ["validate"]
    history = json.loads((artifacts / "repair-history.json").read_text())
    assert history["results"][0]["outcome"] == "failed"


@pytest.mark.parametrize("saved_world", [False, True])
def test_generic_validation_applies_typed_world_patch_transactionally(
    tmp_path, saved_world
) -> None:
    source_root = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source_root.mkdir()
    authoring.mkdir()
    (source_root / "agent.py").write_text("agent", encoding="utf-8")
    source_model = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="accounts",
                columns=(
                    SourceColumn(
                        name="id",
                        logical_type=LogicalType.INTEGER,
                        native_type="integer",
                        nullable=False,
                        has_default=False,
                    ),
                ),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source_model.fingerprint,
        tables=(
            WorldTable(
                source_name="accounts",
                rows=(WorldRow(identity="account-1", values={}),),
            ),
        ),
    )
    if saved_world:
        # The world.sqlite the IR was imported from: the hashed world.
        with sqlite3.connect(authoring / "world.sqlite") as database:
            database.execute("CREATE TABLE accounts (id INTEGER)")
            database.execute("INSERT INTO accounts VALUES (NULL)")
            world = import_sqlite_world(database, source_model, validate=False).world
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    store.write_source_model(source_model)
    store.write_world_ir(world)
    identity = world.tables[0].rows[0].identity
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="accounts.id is missing",
    )

    async def validate(*args):
        candidate = store.read_world_ir()
        try:
            validate_world_ir(candidate, source_model)
        except Exception:
            raise RuntimeValidationError(
                "environment", "invalid", diagnostics=(diagnostic,)
            ) from None
        return 1

    async def repair(*args):
        return WorldIRRepairPatch.create(
            base_world_ir_hash=world.fingerprint,
            operations=(
                RepairPatchOperation(
                    op=RepairPatchOp.SET_VALUE,
                    table="accounts",
                    row_identity=identity,
                    column="id",
                    value=WorldValue.present(LogicalType.INTEGER, 1),
                    reason="required_value_missing",
                    evidence_refs=("source-model:accounts.id",),
                ),
            ),
        )

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    asyncio.run(
        validate_and_repair(
            job, source_root, authoring, validate=validate, repair=repair
        )
    )

    validate_world_ir(store.read_world_ir(), source_model)
    assert (authoring / "generic-harness" / "repair-patch-0001.json").is_file()
    if saved_world:
        # The repair is in the hashed world too, and the IR is what it imports to.
        with sqlite3.connect(authoring / "world.sqlite") as database:
            assert database.execute("SELECT id FROM accounts").fetchall() == [(1,)]
        assert world_ir_is_imported(authoring)
    history = store.read_repair_history()
    assert (
        history.results[0].after_candidate_hash
        != history.results[0].before_candidate_hash
    )


def test_a_repair_world_sqlite_cannot_hold_fails_with_the_validation_error(
    tmp_path,
) -> None:
    source_root = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source_root.mkdir()
    authoring.mkdir()
    (source_root / "agent.py").write_text("agent", encoding="utf-8")
    source_model = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="accounts",
                columns=(
                    SourceColumn(
                        name="id",
                        logical_type=LogicalType.INTEGER,
                        native_type="integer",
                        nullable=False,
                        has_default=False,
                    ),
                ),
            ),
        ),
    )
    path = authoring / "world.sqlite"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE accounts (id INTEGER CHECK (id IS NULL))")
        database.execute("INSERT INTO accounts VALUES (NULL)")
        world = import_sqlite_world(database, source_model, validate=False).world
    before = path.read_bytes()
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    store.write_source_model(source_model)
    store.write_world_ir(world)
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="accounts.id is missing",
    )

    async def validate(*args):
        raise RuntimeValidationError("environment", "invalid", diagnostics=(diagnostic,))

    async def repair(*args):
        return WorldIRRepairPatch.create(
            base_world_ir_hash=world.fingerprint,
            operations=(
                RepairPatchOperation(
                    op=RepairPatchOp.SET_VALUE,
                    table="accounts",
                    row_identity=world.tables[0].rows[0].identity,
                    column="id",
                    value=WorldValue.present(LogicalType.INTEGER, 1),
                    reason="required_value_missing",
                    evidence_refs=("source-model:accounts.id",),
                ),
            ),
        )

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    with pytest.raises(RuntimeValidationError, match="invalid"):
        asyncio.run(
            validate_and_repair(
                job, source_root, authoring, validate=validate, repair=repair
            )
        )

    assert path.read_bytes() == before
    assert store.read_world_ir() == world
    assert store.read_repair_history().results[0].outcome.value == "failed"


@pytest.mark.parametrize("repair", ["a_value_sqlite_changes", "a_null_over_a_default"])
def test_a_repair_world_sqlite_cannot_hold_is_rejected_and_writes_nothing(
    tmp_path, repair
) -> None:
    source_model = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="accounts",
                columns=(
                    SourceColumn(
                        name="zip",
                        logical_type=LogicalType.STRING,
                        native_type="text",
                        nullable=True,
                        has_default=True,
                        default_expression="'00000'",
                    ),
                    SourceColumn(
                        name="note",
                        logical_type=LogicalType.STRING,
                        native_type="text",
                        nullable=True,
                        has_default=False,
                    ),
                ),
            ),
        ),
    )
    path = tmp_path / "world.sqlite"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE accounts (zip INTEGER)")
        database.execute("INSERT INTO accounts VALUES (NULL)")
        world = import_sqlite_world(database, source_model, validate=False).world
    before = path.read_bytes()
    [row] = world.tables[0].rows
    zip_code = (
        WorldValue.present(LogicalType.STRING, "02134")
        if repair == "a_value_sqlite_changes"
        else WorldValue.null(LogicalType.STRING)
    )
    repaired = world.model_copy(
        update={
            "tables": (
                WorldTable(
                    source_name="accounts",
                    rows=(
                        WorldRow(
                            identity=row.identity,
                            values={
                                "zip": zip_code,
                                # A column world.sqlite lacks: added, then undone.
                                "note": WorldValue.present(LogicalType.STRING, "x"),
                            },
                        ),
                    ),
                ),
            )
        }
    )

    with pytest.raises(RepairPatchRejected, match="repair_patch_not_storable"):
        _stored_in_world(tmp_path, repaired, source_model)

    assert path.read_bytes() == before


def _users_with_a_role_default(
    id_default: str | None, role_default: str
) -> SourceModel:
    return SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="users",
                columns=(
                    SourceColumn(
                        name="id",
                        logical_type=LogicalType.INTEGER
                        if id_default
                        else LogicalType.STRING,
                        native_type="integer" if id_default else "text",
                        nullable=False,
                        has_default=id_default is not None,
                        default_expression=id_default,
                    ),
                    SourceColumn(
                        name="role",
                        logical_type=LogicalType.STRING,
                        native_type="text",
                        nullable=False,
                        has_default=True,
                        default_expression=role_default,
                    ),
                ),
                primary_key=("id",),
            ),
        ),
    )


def _with_a_row_added(world: WorldIR, values: dict[str, WorldValue]) -> WorldIR:
    [table] = world.tables
    return WorldIR.create(
        source_model_fingerprint=world.source_model_fingerprint,
        tables=(
            WorldTable(
                source_name=table.source_name,
                rows=tuple(
                    sorted(
                        (*table.rows, WorldRow(identity="added", values=values)),
                        key=lambda row: row.identity,
                    )
                ),
            ),
        ),
    )


def _seeded_columns(source_model: SourceModel, world: WorldIR) -> list[tuple]:
    return sorted(
        operation.columns
        for operation in compile_postgres(source_model, world).operations
        if operation.table == "users"
    )


@pytest.mark.parametrize(
    ("source_default", "sqlite_default"),
    [("'user'::text", "'admin'"), ("now()", "CURRENT_TIMESTAMP")],
)
@pytest.mark.parametrize("left_out", [False, True])
def test_a_repaired_row_keeps_the_source_default_for_a_value_left_absent(
    tmp_path, source_default, sqlite_default, left_out
) -> None:
    source_model = _users_with_a_role_default(None, source_default)
    path = tmp_path / "world.sqlite"
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE users (id TEXT PRIMARY KEY, "
            f"role TEXT DEFAULT {sqlite_default})"
        )
        database.execute("INSERT INTO users VALUES ('u1', 'staff')")
        world = import_sqlite_world(database, source_model).world
    values = {"id": WorldValue.present(LogicalType.STRING, "u2")}
    if not left_out:
        values["role"] = WorldValue.absent()
    repaired = _with_a_row_added(world, values)

    stored = _stored_in_world(tmp_path, repaired, source_model)

    # The seed still leaves role to the source's default, not SQLite's.
    assert _seeded_columns(source_model, stored) == [("id",), ("id", "role")]
    assert _seeded_columns(source_model, stored) == _seeded_columns(
        source_model, repaired
    )
    with sqlite3.connect(path) as database:
        assert database.execute(
            "SELECT role FROM users WHERE id = 'u2'"
        ).fetchall() == [(None,)]


def test_a_repaired_row_sqlite_must_fill_with_its_own_default_is_rejected(
    tmp_path,
) -> None:
    source_model = _users_with_a_role_default(None, "'user'::text")
    path = tmp_path / "world.sqlite"
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE users (id TEXT PRIMARY KEY, "
            "role TEXT NOT NULL DEFAULT 'admin')"
        )
        database.execute("INSERT INTO users VALUES ('u1', 'staff')")
        world = import_sqlite_world(database, source_model).world
    before = path.read_bytes()
    repaired = _with_a_row_added(
        world,
        {
            "id": WorldValue.present(LogicalType.STRING, "u2"),
            "role": WorldValue.absent(),
        },
    )

    with pytest.raises(RepairPatchRejected, match="repair_patch_not_storable"):
        _stored_in_world(tmp_path, repaired, source_model)

    assert path.read_bytes() == before


@pytest.mark.parametrize("autoincrement", ["", " AUTOINCREMENT"])
def test_a_repaired_row_left_without_its_serial_key_takes_the_next_rowid(
    tmp_path, autoincrement
) -> None:
    source_model = _users_with_a_role_default(
        "nextval('users_id_seq'::regclass)", "'user'::text"
    )
    path = tmp_path / "world.sqlite"
    with sqlite3.connect(path) as database:
        database.execute(
            f"CREATE TABLE users (id INTEGER PRIMARY KEY{autoincrement}, role TEXT)"
        )
        database.execute("INSERT INTO users VALUES (1, 'staff')")
        world = import_sqlite_world(database, source_model).world
    repaired = _with_a_row_added(
        world, {"role": WorldValue.present(LogicalType.STRING, "admin")}
    )

    stored = _stored_in_world(tmp_path, repaired, source_model)

    assert sorted(
        (row.values["id"].value, row.values["role"].value)
        for row in stored.tables[0].rows
    ) == [(1, "staff"), (2, "admin")]


@pytest.mark.parametrize("id_default", ["100", "'100'::integer"])
def test_a_repaired_row_left_without_a_plain_integer_default_is_rejected(
    tmp_path, id_default
) -> None:
    """Only a sequence numbers an omitted key; SQLite's rowid would override 100."""
    source_model = _users_with_a_role_default(id_default, "'user'::text")
    path = tmp_path / "world.sqlite"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, role TEXT)")
        database.execute("INSERT INTO users VALUES (1, 'staff')")
        world = import_sqlite_world(database, source_model).world
    before = path.read_bytes()
    repaired = _with_a_row_added(
        world, {"role": WorldValue.present(LogicalType.STRING, "admin")}
    )

    with pytest.raises(RepairPatchRejected, match="repair_patch_not_storable"):
        _stored_in_world(tmp_path, repaired, source_model)

    assert path.read_bytes() == before


def test_generic_validation_rejects_unchanged_compiler_failure(tmp_path) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="schema_type_mismatch",
        message="expected array, got string",
    )
    calls = []

    async def validate(*args):
        calls.append("validate")
        raise RuntimeValidationError(
            "environment", "invalid", diagnostics=(diagnostic,)
        )

    async def repair(*args):
        pytest.fail("compiler failures must not invoke model repair")

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    with pytest.raises(RuntimeValidationError):
        asyncio.run(
            validate_and_repair(
                job, source, authoring, validate=validate, repair=repair
            )
        )

    assert calls == ["validate", "validate"]
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text()
    )
    assert [item["action"] for item in history["decisions"]] == [
        RepairAction.RECOMPILE.value,
        RepairAction.REJECT.value,
    ]


def test_generic_validation_retries_infrastructure_without_reauthoring(
    tmp_path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    calls = []
    waits = []

    async def validate(*args):
        calls.append("validate")
        if len(calls) == 1:
            raise RuntimeValidationError("infrastructure", "temporary outage")
        return 1

    async def repair(*args):
        pytest.fail("infrastructure failures must not invoke model repair")

    async def sleeper(seconds):
        waits.append(seconds)

    controller = RepairController(
        RepairBudgets(
            infrastructure_retries_per_candidate=1,
            infrastructure_initial_backoff_seconds=0,
            infrastructure_jitter_ratio=0,
        )
    )
    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=validate,
            repair=repair,
            controller=controller,
            sleeper=sleeper,
        )
    )

    assert calls == ["validate", "validate"]
    assert waits == [0]
    assert [item.action for item in controller.history.decisions] == [
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.CERTIFY,
    ]


@pytest.mark.parametrize("changing_evidence", [False, True])
@pytest.mark.parametrize(
    "code", ["external_service_unavailable", "chat_ingress_timeout"]
)
def test_initial_materialization_does_not_grant_extra_infrastructure_retries(
    tmp_path,
    changing_evidence,
    code,
):
    source, authoring = tmp_path / "source", tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    calls = []

    async def validate(*args):
        calls.append("validate")
        generated = authoring / "generic-harness"
        generated.mkdir(exist_ok=True)
        for name in ("source-model.json", "world-ir.json"):
            (generated / name).write_text(
                json.dumps(
                    {
                        "fingerprint": len(calls) if changing_evidence else "stable",
                    }
                )
            )
        raise RuntimeValidationError(
            "environment",
            "temporary outage",
            diagnostics=[
                HarnessDiagnostic.create(
                    stage=HarnessStage.CONNECTING_AGENT,
                    component="chat_ingress",
                    code=code,
                    message="temporary outage",
                ),
            ],
        )

    async def repair(*args):
        pytest.fail("Infrastructure retries must not rewrite the candidate")

    async def sleeper(seconds):
        pass

    controller = RepairController(
        RepairBudgets(
            environment_patches=0,
            infrastructure_retries_per_candidate=2,
            infrastructure_initial_backoff_seconds=0,
            infrastructure_jitter_ratio=0,
        )
    )
    with pytest.raises(RuntimeValidationError, match="temporary outage"):
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                repair=repair,
                controller=controller,
                sleeper=sleeper,
            )
        )
    assert len(calls) == 3
    assert [item.action for item in controller.history.decisions] == [
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.REJECT,
    ]


def _setup_simulator_probe_env(tmp_path: Path):
    from fi.alk.harness.chat_readiness import probe_chat_workflow
    from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface

    source, authoring, bundle = (
        tmp_path / "source",
        tmp_path / "authoring",
        tmp_path / "bundle",
    )
    source.mkdir()
    authoring.mkdir()
    bundle.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    contract = AgentContract(
        runtime=Runtime(
            language="python",
            command=["python", "app.py"],
            interface=RuntimeInterface(
                kind="http",
                port=8000,
                method="POST",
                path="/chat",
                request_template={"message": "{{new_message_content}}"},
                response_path="content",
            ),
        )
    )
    (bundle / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    scenario_dir = bundle / "scenarios" / "private"
    scenario_dir.mkdir(parents=True)
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "private",
                "name": "private",
                "instruction": "Look up account",
            }
        ),
        encoding="utf-8",
    )

    async def validate(job, src, auth):
        await probe_chat_workflow(
            job=job,
            source=src,
            bundle=bundle,
            authoring=auth,
            work_directory=tmp_path,
            runtime=SimpleNamespace(
                metadata={"observation_mode": "native"},
                world_index=0,
                endpoints={
                    "target_http": SimpleNamespace(
                        address="http://127.0.0.1:9", protocol="http"
                    )
                },
            ),
            scenario=SimpleNamespace(scenario_key="private", scenario_id="private-id"),
            candidate_hash="candidate",
            bundle_digest="bundle",
            secret_values={},
            redaction_values={},
            timeout=5,
        )
        return 1

    return source, authoring, validate


_SIMULATOR_RETRY_BUDGETS = [
    pytest.param(
        RepairBudgets(
            compiler_candidates=0,
            environment_patches=0,
            scenario_patches=0,
            infrastructure_retries_per_candidate=2,
            infrastructure_initial_backoff_seconds=0,
            infrastructure_jitter_ratio=0,
        ),
        id="certify_only_budgets",
    ),
    pytest.param(
        RepairBudgets(
            runtime_patches=8,
            environment_patches=4,
            infrastructure_retries_per_candidate=2,
            infrastructure_initial_backoff_seconds=0,
            infrastructure_jitter_ratio=0,
        ),
        id="authoring_budgets",
    ),
]


@pytest.mark.parametrize("budgets", _SIMULATOR_RETRY_BUDGETS)
def test_validate_and_repair_retries_transient_simulator_failed_and_passes(
    tmp_path, monkeypatch, budgets
) -> None:
    from fi.alk.harness import chat_call_runner, failure_record
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    source, authoring, validate = _setup_simulator_probe_env(tmp_path)
    record_path = tmp_path / "failure-record.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", record_path)

    attempts: list[int] = []

    async def conversation(_target, *_args):
        attempt = len(attempts) + 1
        attempts.append(attempt)
        if attempt == 1:
            return Transcript(
                exchanges=[],
                calls=[],
                ended=SIMULATOR_FAILED,
                notices=[
                    {
                        "code": "simulator_failed",
                        "message": (
                            "The simulated customer's model failed (simulator model did not answer: "
                            "the model call failed (502): no detail given), so this trial cannot be graded."
                        ),
                    }
                ],
            )
        return Transcript(
            exchanges=[
                Exchange("customer", "Look up account A-1"),
                Exchange("agent", "Account A-1 is active."),
            ],
            calls=[Call(name="lookup_account", arguments={"id": "A-1"}, ok=True)],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    async def repair(*_args):
        pytest.fail(
            "transient simulator_failed must retry infrastructure, never invoke model repair"
        )

    waits: list[float] = []

    async def sleeper(seconds: float) -> None:
        waits.append(seconds)

    controller = RepairController(budgets)
    job = SimpleNamespace(
        metadata={"generic_harness_v1": True},
        require_tool_workflow=True,
        scenario_count=1,
    )
    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=validate,
            repair=repair,
            controller=controller,
            sleeper=sleeper,
        )
    )

    assert attempts == [1, 2]
    assert waits == [0]
    assert [item.action for item in controller.history.decisions] == [
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.CERTIFY,
    ]
    assert not record_path.exists()


@pytest.mark.parametrize("budgets", _SIMULATOR_RETRY_BUDGETS)
def test_validate_and_repair_exhausted_simulator_failed_fails_as_infrastructure_not_agent(
    tmp_path, monkeypatch, budgets
) -> None:
    from platform_failure_rules import assert_platform_reads

    from fi.alk.harness import chat_call_runner, failure_record
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_file import write_failure_file
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Transcript

    source, authoring, validate = _setup_simulator_probe_env(tmp_path)
    record_path = tmp_path / "failure-record.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", record_path)

    attempts: list[int] = []

    async def conversation(_target, *_args):
        attempts.append(len(attempts) + 1)
        return Transcript(
            exchanges=[],
            calls=[],
            ended=SIMULATOR_FAILED,
            notices=[
                {
                    "code": "simulator_failed",
                    "message": (
                        "The simulated customer's model failed (simulator model did not answer: "
                        "the model call failed (502): no detail given), so this trial cannot be graded."
                    ),
                }
            ],
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    async def repair(*_args):
        pytest.fail(
            "exhausted simulator_failed must never trigger authoring or runtime repair"
        )

    async def sleeper(_seconds: float) -> None:
        return None

    controller = RepairController(budgets)
    job = SimpleNamespace(
        metadata={"generic_harness_v1": True},
        require_tool_workflow=True,
        scenario_count=1,
    )

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=validate,
                repair=repair,
                controller=controller,
                sleeper=sleeper,
            )
        )

    err = exc_info.value
    assert attempts == [1, 2, 3]
    assert [item.action for item in controller.history.decisions] == [
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.REJECT,
    ]
    assert err.diagnostics[0].code == "simulator_failed"
    assert err.diagnostics[0].domain is FailureDomain.INFRASTRUCTURE
    assert err.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert err.diagnostics[0].retryable is True
    assert err.failure is not None
    assert err.failure.domain is FailureDomain.INFRASTRUCTURE
    assert err.failure.code == "simulator_failed"
    assert err.failure.retryable is True
    written_path = write_failure_file(err.failure, tmp_path / "failure-out")
    assert_platform_reads(json.loads(written_path.read_text(encoding="utf-8")))
    assert "Required tool evidence was not captured" not in str(err)
    recorded = json.loads(record_path.read_text(encoding="utf-8"))
    assert recorded["domain"] == "harness"
    assert recorded["code"] == "simulator_failed"


def test_generic_candidate_hash_ignores_repository_metadata_and_own_artifacts(
    tmp_path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    (source / ".git").mkdir(parents=True)
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    (authoring / "world.sqlite").write_text("world", encoding="utf-8")
    before = _generic_candidate_hash(source, authoring)

    (source / ".git" / "index").write_text("moving metadata", encoding="utf-8")
    (authoring / "generic-harness").mkdir()
    (authoring / "generic-harness" / "repair-history.json").write_text(
        "changing history", encoding="utf-8"
    )

    assert _generic_candidate_hash(source, authoring) == before


@pytest.mark.parametrize("invariants_status", ["passed", "not_applicable"])
def test_runtime_evidence_reads_generic_models_when_world_isolation_not_run(
    tmp_path, monkeypatch, invariants_status
) -> None:
    from fi.alk.harness import certification

    captured = {}

    class Store:
        def __init__(self, _root):
            pass

        def read_source_model(self):
            return SimpleNamespace(fingerprint="sha256:" + "b" * 64, engine="none")

        def read_world_ir(self):
            return SimpleNamespace(fingerprint="sha256:" + "c" * 64)

        def write_runtime_evidence(self, evidence):
            captured["evidence"] = evidence

        def write_tool_certification(self, report):
            captured["report"] = report

        def write_action_certification(self, report):
            captured["action_report"] = report

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", Store)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    from fi.alk.harness.source_data_invariants import ARTIFACT

    (authoring / ARTIFACT).write_text(json.dumps({"status": invariants_status}))
    report = SimpleNamespace(certified_or_runtime_only=1, total=1)
    action_report = SimpleNamespace(passed=1, certified=1, executable=1, total=1)
    manifest = SimpleNamespace(
        provenance=SimpleNamespace(source_digest="a" * 64),
        digest="sha256:" + "d" * 64,
    )

    _write_runtime_evidence(
        job=SimpleNamespace(),
        authoring=authoring,
        manifest=manifest,
        count=1,
        external_provider=False,
        tool_report=report,
        action_report=action_report,
        reset_equivalence=CheckStatus.PASSED,
        world_isolation=CheckStatus.NOT_RUN,
        chat_ingress=CheckStatus.PASSED,
    )

    evidence = captured["evidence"]
    assert evidence.source_schema_hash == "sha256:" + "b" * 64
    assert evidence.world_ir_hash == "sha256:" + "c" * 64
    assert evidence.compiler_version == "futureagi.no-state-compiler.v1"
    assert evidence.checks.schema_and_seed is CheckStatus.PASSED
    assert evidence.checks.world_isolation is CheckStatus.NOT_RUN
    assert evidence.one_world_at_a_time is False
    assert evidence.checks.source_invariants.value == invariants_status
    if invariants_status == "not_applicable":
        assert any("private application state" in item for item in evidence.limitations)


def test_fixed_port_single_world_marks_concurrent_isolation_not_applicable() -> None:
    assert (
        _world_isolation_status(
            {
                "conformance": None,
                "degrade_reason": "fixed_port",
                "effective_parallelism": 1,
            }
        )
        is CheckStatus.NOT_APPLICABLE
    )
    assert (
        _world_isolation_status(
            {
                "conformance": None,
                "degrade_reason": "fixed_port",
                "effective_parallelism": 2,
            }
        )
        is CheckStatus.NOT_RUN
    )
    assert _world_isolation_status({"conformance": True}) is CheckStatus.PASSED


@pytest.mark.parametrize(
    "build_output",
    [
        # Parallel worlds 1 as asked: the conformance gate never runs, nothing degraded.
        {"conformance": None, "conformance_reason": None, "requested_parallelism": 1,
         "effective_parallelism": 1, "degrade_reason": None},
        # A second world would not start, so the runtime fell back to one.
        {"conformance": None, "requested_parallelism": 4, "effective_parallelism": 1,
         "degrade_reason": "world_start_failed"},
    ],
    ids=["asked_for_one_world", "fell_back_to_one_world"],
)
def test_one_world_at_a_time_has_no_concurrent_isolation_to_certify(build_output) -> None:
    # One world at a time has no concurrent boundary: NOT_APPLICABLE (with its limitation) is what the
    # certificate gate accepts, NOT_RUN is what it refuses.
    assert _world_isolation_status(build_output) is CheckStatus.NOT_APPLICABLE


@pytest.mark.parametrize(
    "build_output",
    [
        {"conformance": None, "effective_parallelism": 2, "degrade_reason": None},
        {"conformance": None},
        {},
    ],
    ids=["two_worlds_unproved", "parallelism_unknown", "no_build_output"],
)
def test_unproved_isolation_above_one_world_stays_not_run(build_output) -> None:
    assert _world_isolation_status(build_output) is CheckStatus.NOT_RUN


def test_external_provider_runtime_evidence_marks_state_checks_not_applicable(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import certification

    captured = {}

    class Store:
        def __init__(self, _root):
            pass

        def write_runtime_evidence(self, evidence):
            captured["evidence"] = evidence

        def write_tool_certification(self, _report):
            pass

        def write_action_certification(self, _report):
            pass

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", Store)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    report = SimpleNamespace(certified_or_runtime_only=0, total=0)
    action_report = SimpleNamespace(certified=0, executable=0, total=0)
    manifest = SimpleNamespace(
        provenance=SimpleNamespace(source_digest="a" * 64),
        digest="sha256:" + "d" * 64,
    )

    _write_runtime_evidence(
        job=SimpleNamespace(),
        authoring=authoring,
        manifest=manifest,
        count=1,
        external_provider=True,
        tool_report=report,
        action_report=action_report,
        reset_equivalence=CheckStatus.NOT_APPLICABLE,
        world_isolation=CheckStatus.NOT_APPLICABLE,
        chat_ingress=CheckStatus.NOT_APPLICABLE,
    )

    checks = captured["evidence"].checks
    assert checks.schema_and_seed is CheckStatus.NOT_APPLICABLE
    assert checks.source_invariants is CheckStatus.NOT_APPLICABLE
    assert checks.reset_equivalence is CheckStatus.NOT_APPLICABLE
    assert checks.world_isolation is CheckStatus.NOT_APPLICABLE
    # An external provider's isolation is not applicable for another reason: it is not one world at a time.
    assert captured["evidence"].one_world_at_a_time is False


def test_one_world_at_a_time_is_recorded_as_a_field_not_only_as_a_sentence(tmp_path, monkeypatch) -> None:
    from fi.alk.harness import certification

    captured = {}

    class Store:
        def __init__(self, _root):
            pass

        def read_source_model(self):
            return SimpleNamespace(fingerprint="sha256:" + "b" * 64, engine="none")

        def read_world_ir(self):
            return SimpleNamespace(fingerprint="sha256:" + "c" * 64)

        def write_runtime_evidence(self, evidence):
            captured["evidence"] = evidence

        def write_tool_certification(self, _report):
            pass

        def write_action_certification(self, _report):
            pass

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", Store)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    manifest = SimpleNamespace(
        provenance=SimpleNamespace(source_digest="a" * 64),
        digest="sha256:" + "d" * 64,
    )

    _write_runtime_evidence(
        job=SimpleNamespace(),
        authoring=authoring,
        manifest=manifest,
        count=1,
        external_provider=False,
        tool_report=SimpleNamespace(certified_or_runtime_only=1, total=1),
        action_report=SimpleNamespace(passed=1, certified=1, executable=1, total=1),
        reset_equivalence=CheckStatus.PASSED,
        world_isolation=CheckStatus.NOT_APPLICABLE,
        chat_ingress=CheckStatus.PASSED,
    )

    evidence = captured["evidence"]
    assert evidence.one_world_at_a_time is True
    assert any("one world at a time" in item for item in evidence.limitations)


def test_write_runtime_evidence_records_stubbed_stdio_mcp_limitation(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import certification
    from fi.alk.harness.mcp_stdio_plan import STDIO_VALIDATION_ENV

    captured = {}

    class Store:
        def __init__(self, _job):
            pass

        def read_source_model(self):
            return SimpleNamespace(fingerprint="sha256:" + "b" * 64, engine="none")

        def read_world_ir(self):
            return SimpleNamespace(fingerprint="sha256:" + "c" * 64)

        def write_runtime_evidence(self, evidence):
            captured["evidence"] = evidence

        def write_tool_certification(self, _report):
            pass

        def write_action_certification(self, _report):
            pass

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", Store)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    manifest = SimpleNamespace(
        provenance=SimpleNamespace(source_digest="a" * 64),
        digest="sha256:" + "d" * 64,
        processes=(
            SimpleNamespace(name="agent", environment={STDIO_VALIDATION_ENV: "1"}),
        ),
    )

    _write_runtime_evidence(
        job=SimpleNamespace(),
        authoring=authoring,
        manifest=manifest,
        count=1,
        external_provider=False,
        tool_report=SimpleNamespace(certified_or_runtime_only=1, total=1),
        action_report=SimpleNamespace(passed=1, certified=1, executable=1, total=1),
        reset_equivalence=CheckStatus.PASSED,
        world_isolation=CheckStatus.NOT_APPLICABLE,
        chat_ingress=CheckStatus.PASSED,
    )

    evidence = captured["evidence"]
    assert (
        "stdio MCP servers declared in .mcp.json were stubbed during runtime validation; no real MCP tools ran"
        in evidence.limitations
    )


@pytest.mark.parametrize(
    "source_invariants", [CheckStatus.PASSED, CheckStatus.NOT_APPLICABLE]
)
def test_generic_certificate_combines_runtime_evidence_and_repair_history(
    tmp_path,
    source_invariants,
    monkeypatch,
) -> None:
    import fi.alk

    monkeypatch.setattr(fi.alk, "__version__", "0.3.1")
    authoring = tmp_path / "authoring"
    store = GenericHarnessArtifactStore(authoring / "generic-harness")

    def digest(character):
        return "sha256:" + character * 64

    store.write_runtime_evidence(
        RuntimeValidationEvidence(
            source_digest=digest("a"),
            source_schema_hash=digest("b"),
            world_ir_hash=digest("c"),
            compiler_version="compiler-v1",
            bundle_digest=digest("d"),
            contract_hash=digest("e"),
            scenario_set_hash=digest("f"),
            checks=CertificationChecks(
                static=CheckStatus.PASSED,
                schema_and_seed=CheckStatus.PASSED,
                scenario_setup_ready="2/2",
                source_invariants=source_invariants,
            ),
            limitations=("tool trajectories not run",),
            one_world_at_a_time=True,
        )
    )
    controller = RepairController()
    controller.decide(
        CandidateObservation(candidate_hash=digest("0"), phase=RepairPhase.ENVIRONMENT)
    )
    job = SimpleNamespace(
        source=SimpleNamespace(repository="future-agi/example", commit_sha="1" * 40),
        metadata={"daytona_snapshot": "snapshot-r1"},
    )

    agent = tmp_path / "agent"
    info = agent / ".venv/lib/python3.11/site-packages/langchain_core-0.3.12.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: langchain-core\nVersion: 0.3.12\n", encoding="utf-8"
    )

    _write_generic_certificate(job, authoring, controller.history, agent)

    certificate = store.read_certification()
    assert certificate.status.value == "certified"
    assert certificate.source.repository == "future-agi/example"
    # The frameworks are read from the agent's own source, beside the job's repository.
    assert certificate.runtime.frameworks == {"langchain-core": "0.3.12"}
    assert certificate.runtime.harness_version == "0.3.1"
    assert certificate.runtime.snapshot == "snapshot-r1"
    assert certificate.runtime.validation_attempts == 1
    assert certificate.runtime.one_world_at_a_time is True
    assert certificate.checks.scenario_setup_ready == "2/2"
    assert certificate.checks.source_invariants is source_invariants
    assert (
        json.loads((authoring / "runtime-validation.json").read_text())["fingerprint"]
        == certificate.fingerprint
    )


@pytest.mark.parametrize("bad_setup", [False, True])
def test_runtime_gate_resets_each_scenario_and_preserves_execution_secrets(
    tmp_path, monkeypatch, bad_setup
):
    from fi.alk.harness import (
        bundle_author_v2,
        hosted_entrypoint,
        outbound,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
    )

    original = tmp_path / "execution-secrets.json"
    original.write_text('{"TEST_SECRET":"target-secret-value"}')
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    calls = []

    async def invariants(*args, **kwargs):
        return []

    monkeypatch.setattr(source_data_invariants, "author_invariants", invariants)

    class Provider:
        def __init__(self, **kwargs):
            assert kwargs["secrets_path"] != original
            assert kwargs["secrets_path"].read_bytes() == original.read_bytes()

        async def provision(self, *args, **kwargs):
            actual_provider = provider_type(
                cpu_observer=lambda: None, mem_observer=lambda: None
            )
            assert actual_provider._run_admission(1, kwargs["work_directory"]) == 1
            assert process_runtime._read_job_id(kwargs["work_directory"]) == "job-123"
            calls.append("provision")
            return [SimpleNamespace(endpoints={}, world_index=0)]

        async def reset(self, *args, **kwargs):
            calls.append("reset")

        async def close(self, **kwargs):
            calls.append("close")

    class World:
        def read_only(self):
            return self

    class Factory:
        def __init__(self, work, bundle):
            pass

        async def create(self, *args, **kwargs):
            return World()

    def setup(world):
        calls.append("setup")
        if bad_setup:
            raise ValueError("bad target-secret-value")

    provider_type = process_runtime.ProcessRuntimeProvider
    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", Factory)
    monkeypatch.setattr(
        bundle_author_v2,
        "author_bundle_v2",
        lambda **kwargs: SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            )
        ),
    )
    monkeypatch.setattr(
        process_preflight, "preflight_bundle", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        outbound,
        "load_capabilities",
        lambda *, unlink: (
            SimpleNamespace(attempt_id="test", expires_at=None)
            if unlink is False
            else pytest.fail("validation consumed execution capabilities")
        ),
    )
    monkeypatch.setattr(
        scenario_source,
        "load_scenarios",
        lambda bundle, *, defer_execution: [
            SimpleNamespace(scenario_key=str(i), setup=setup, ready=lambda world: True)
            for i in range(2)
        ],
    )
    job = SimpleNamespace(
        job_id="job-123",
        agent=SimpleNamespace(secret_refs={}),
        scenario_count=2,
        seed=0,
        runtime=SimpleNamespace(cpu_units=4, memory_mb=8192),
    )
    if bad_setup:
        with pytest.raises(RuntimeValidationError) as error:
            asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=original))
        assert "target-secret-value" not in str(error.value)
        assert "0: setup:" in str(error.value)
        assert "1: setup:" in str(error.value)
        assert calls == [
            "provision",
            "reset",
            "reset",
            "reset",
            "setup",
            "reset",
            "setup",
            "reset",
            "setup",
            "reset",
            "setup",
            "close",
        ]
    else:
        assert (
            asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=original))
            == 2
        )
        assert calls == [
            "provision",
            "reset",
            "reset",
            "reset",
            "setup",
            "reset",
            "setup",
            "close",
        ]
    assert original.exists()


def test_runtime_validation_loads_scenario_modules_without_execution(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from fi.alk.harness import (
        authoring_runtime_validation as module,
        bundle_author_v2,
        hosted_entrypoint,
        hosted_scheduler,
        process_preflight,
        source_data_invariants,
    )

    authoring = tmp_path / 'authoring'
    authoring.mkdir()
    original = tmp_path / 'execution-secrets.json'
    original.write_text('{}')
    phases = []
    runtime = SimpleNamespace(endpoints={}, world_index=0)
    provider = SimpleNamespace(provision=AsyncMock(return_value=[runtime]),
                               reset=AsyncMock(), close=AsyncMock())
    world = SimpleNamespace()
    world.read_only = lambda: world
    factory = SimpleNamespace(create=AsyncMock(return_value=world))

    def compile_bundle(*, output, **kwargs):
        folder = output / 'scenarios/case'
        (folder / 'checks').mkdir(parents=True)
        (folder / 'scenario.json').write_text(json.dumps({
            'scenario_key': 'case', 'sub_goals': ['works'], 'instruction': 'test',
        }))
        for relative, entry in [('setup.py', 'setup'), ('ready.py', 'ready'), ('checks/works.py', 'check')]:
            args = 'world, calls' if entry == 'check' else 'world'
            (folder / relative).write_text(
                "raise RuntimeError('scenario module executed in controller')\n"
                f'def {entry}({args}):\n    return None\n'
            )
        (output / 'contract.json').write_text('{"modality":"chat","tools":[]}')
        return SimpleNamespace(runtime=BundleRuntimeV2(kind=RuntimeKindV2.PROCESS,
                                                       evidence_seam=EvidenceSeam.HTTP_TOOL))

    async def phase(fn, target, *, phase, **kwargs):
        # The controller passes source to the existing phase worker without evaluating it.
        assert fn._alk_entry == phase
        assert 'scenario module executed in controller' in fn._alk_source
        phases.append(phase)
        return SimpleNamespace(value=True, failure=None)

    monkeypatch.setattr(bundle_author_v2, 'author_bundle_v2', compile_bundle)
    monkeypatch.setattr(process_preflight, 'preflight_bundle', lambda *args, **kwargs: None)
    monkeypatch.setattr(module, '_runtime_provider', lambda *args, **kwargs: provider)
    monkeypatch.setattr(module, 'play_this_attempt', AsyncMock())
    monkeypatch.setattr(hosted_entrypoint, 'ProcessWorldFactory', lambda *args: factory)
    monkeypatch.setattr(hosted_scheduler, '_run_phase', phase)
    monkeypatch.setattr(source_data_invariants, 'check_invariants', AsyncMock())
    job = SimpleNamespace(job_id='validation-1', agent=SimpleNamespace(secret_refs={}),
                          scenario_count=1, seed=0, runtime=SimpleNamespace(cpu_units=1, memory_mb=4096))
    assert asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=original,
                                     local_runtime=True, skip_invariants=True)) == 1
    assert phases == ['setup', 'ready']


def test_connect_only_provider_validation_does_not_invent_source_data_review(
    tmp_path, monkeypatch
):
    from fi.alk.harness import (
        bundle_author_v2,
        hosted_entrypoint,
        outbound,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
    )

    original = tmp_path / "execution-secrets.json"
    original.write_text('{"RETELL_API_KEY":"secret"}')
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    calls = []

    async def forbidden_review(*_args, **_kwargs):
        pytest.fail(
            "connect-only provider state cannot be reviewed as local source data"
        )

    monkeypatch.setattr(source_data_invariants, "author_invariants", forbidden_review)

    class Provider:
        def __init__(self, **_kwargs):
            pass

        async def provision(self, *_args, **_kwargs):
            calls.append("provision")
            return [SimpleNamespace(endpoints={}, world_index=0)]

        async def reset(self, *_args, **_kwargs):
            calls.append("reset")

        async def close(self, **_kwargs):
            calls.append("close")

    class World:
        def read_only(self):
            return self

    class Factory:
        def __init__(self, _work, _bundle):
            pass

        async def create(self, *_args, **_kwargs):
            return World()

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", Factory)
    monkeypatch.setattr(
        bundle_author_v2,
        "author_bundle_v2",
        lambda **_kwargs: SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            )
        ),
    )
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *_a, **_k: None)
    monkeypatch.setattr(
        outbound,
        "load_capabilities",
        lambda *, unlink: SimpleNamespace(attempt_id="test", expires_at=None),
    )
    monkeypatch.setattr(
        scenario_source,
        "load_scenarios",
        lambda _bundle, *, defer_execution: [
            SimpleNamespace(
                scenario_key="one",
                setup=lambda _world: None,
                ready=lambda _world: True,
            )
        ],
    )
    job = HarnessJob(
        job_id="job-provider",
        run_id="run-provider",
        execution="hosted",
        source={"kind": "provider"},
        agent={
            "connector": "retell",
            "mode": "connect_only",
            "config": {"agent_id": "agent_test"},
            "secret_refs": {
                "api_key": {
                    "manager": "platform-vault",
                    "key": "retell-key",
                    "purpose": "target_provider",
                }
            },
        },
        scenario_count=1,
        runtime={"isolation": "dedicated_vm"},
    )

    assert (
        asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=original)) == 1
    )
    assert calls == ["provision", "reset", "close"]


def _sourced(entry, source):
    def function(*_args):
        return None

    function._alk_source = source
    function._alk_entry = entry
    return function


def _noop(entry):
    return _sourced(
        entry, f'def {entry}(world):\n    """Nothing beyond the base world."""\n'
    )


def test_does_nothing_reads_only_a_bare_function_as_a_no_op():
    from fi.alk.harness.scenario_source import does_nothing

    assert does_nothing(_noop("setup"))
    assert does_nothing(_sourced("ready", "def ready(world):\n    return None\n"))
    assert does_nothing(_sourced("setup", "def setup(world):\n    pass\n"))
    for source in (
        "def setup(world):\n    world.insert('t', {})\n",
        "import os\ndef setup(world):\n    pass\n",
        "def setup(world, seed=print('x')):\n    pass\n",
        "def setup(world):\n    return True\n",
        "def other(world):\n    pass\n",
    ):
        assert not does_nothing(_sourced("setup", source)), source
    assert not does_nothing(lambda _world: None)


def test_connect_only_validation_walks_only_scenarios_whose_setup_does_something(
    tmp_path, monkeypatch
):
    from fi.alk.harness import (
        bundle_author_v2,
        hosted_entrypoint,
        outbound,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
    )

    original = tmp_path / "execution-secrets.json"
    original.write_text('{"RETELL_API_KEY":"secret"}')
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    calls = []

    async def forbidden_review(*_args, **_kwargs):
        pytest.fail(
            "connect-only provider state cannot be reviewed as local source data"
        )

    monkeypatch.setattr(source_data_invariants, "author_invariants", forbidden_review)

    class Provider:
        def __init__(self, **_kwargs):
            pass

        async def provision(self, *_args, **_kwargs):
            calls.append("provision")
            return [SimpleNamespace(endpoints={}, world_index=0)]

        async def reset(self, *_args, **_kwargs):
            calls.append("reset")

        async def close(self, **_kwargs):
            calls.append("close")

    class World:
        def read_only(self):
            return self

    class Factory:
        def __init__(self, _work, _bundle):
            pass

        async def create(self, *_args, **_kwargs):
            return World()

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", Factory)
    monkeypatch.setattr(
        bundle_author_v2,
        "author_bundle_v2",
        lambda **_kwargs: SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            )
        ),
    )
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *_a, **_k: None)
    monkeypatch.setattr(
        outbound,
        "load_capabilities",
        lambda *, unlink: SimpleNamespace(attempt_id="test", expires_at=None),
    )
    monkeypatch.setattr(
        scenario_source,
        "load_scenarios",
        lambda _bundle, *, defer_execution: (
            [
                SimpleNamespace(
                    scenario_key=f"quiet-{index}",
                    setup=_noop("setup"),
                    ready=_noop("ready"),
                )
                for index in range(3)
            ]
            + [
                SimpleNamespace(
                    scenario_key="seeds",
                    setup=_sourced(
                        "setup", "def setup(world):\n    world.insert('t', {})\n"
                    ),
                    ready=_noop("ready"),
                )
            ]
        ),
    )
    job = HarnessJob(
        job_id="job-provider",
        run_id="run-provider",
        execution="hosted",
        source={"kind": "provider"},
        agent={
            "connector": "retell",
            "mode": "connect_only",
            "config": {"agent_id": "agent_test"},
            "secret_refs": {
                "api_key": {
                    "manager": "platform-vault",
                    "key": "retell-key",
                    "purpose": "target_provider",
                }
            },
        },
        scenario_count=4,
        runtime={"isolation": "dedicated_vm"},
    )

    assert (
        asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=original)) == 4
    )
    assert calls == ["provision", "reset", "close"]


def _validate_with_stubs(
    tmp_path,
    monkeypatch,
    *,
    runtime=None,
    certified=None,
    allow_db_clones=True,
    on_reset=None,
    modality="voice",
    endpoints=None,
    scenarios=None,
    evidence=None,
    provider_metadata=None,
    job_fields=None,
):
    """validate_once over a generic contract with every collaborator stubbed; the clones made."""
    from fi.alk.harness import (
        action_certification,
        authoring_runtime_validation,
        bundle_author_v2,
        certification,
        contract,
        hosted_entrypoint,
        outbound,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
        tool_certification,
    )

    original = tmp_path / "execution-secrets.json"
    original.write_text("{}")
    authoring = tmp_path / "authoring"
    (authoring / "generic-harness").mkdir(parents=True)
    (authoring / "contract.json").write_text("{}")
    clones = []
    runtime_endpoints = {} if endpoints is None else endpoints
    scenario_list = (
        scenarios
        if scenarios is not None
        else [
            SimpleNamespace(
                scenario_key=str(i),
                setup=lambda world: None,
                ready=lambda world: True,
            )
            for i in range(10)
        ]
    )

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, work_directory, **kwargs):
            (work_directory / "artifacts").mkdir()
            (work_directory / "artifacts" / "build.json").write_text("{}")
            return [SimpleNamespace(endpoints=runtime_endpoints, world_index=0)]

        async def clone_world_database(self, runtime, name):
            if not allow_db_clones:
                return None
            clones.append(name)
            return runtime

        async def reset(self, *args, **kwargs):
            if on_reset is not None:
                on_reset(*args, **kwargs)

        async def close(self, **kwargs):
            pass

    class World:
        def read_only(self):
            return self

    class Factory:
        def __init__(self, work, bundle=None):
            pass

        async def create(self, *args, **kwargs):
            return World()

    class Store:
        RUNTIME_EVIDENCE = CERTIFICATION = "unused"

        def __init__(self, root):
            pass

        def read_source_model(self):
            return SimpleNamespace(actions=[])

        def write_action_certification(self, report):
            pass

    async def no_invariants(*args, **kwargs):
        return []

    def author_bundle(**kwargs):
        kwargs["output"].mkdir()
        (kwargs["output"] / "contract.json").write_text("{}")
        return SimpleNamespace(
            digest="sha256:test",
            metadata={},
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            ),
        )

    class _StubAgentContract:
        @classmethod
        def model_validate_json(cls, text):
            return SimpleNamespace(
                modality=modality, runtime=runtime, tool_names=lambda: [], tools=[]
            )

    for module, name, value in (
        (authoring_runtime_validation, "_database_lanes", lambda: 3),
        (authoring_runtime_validation, "_world_isolation_status", lambda output: None),
        (
            authoring_runtime_validation,
            "world_state_digest",
            lambda world, *, source_only: "baseline",
        ),
        (
            authoring_runtime_validation,
            "_GeneratedWorldActionAdapter",
            lambda world: None,
        ),
        (
            authoring_runtime_validation,
            "_setup_check_keys",
            lambda *args: [str(i) for i in range(len(scenario_list))],
        ),
        (
            authoring_runtime_validation,
            "_write_runtime_evidence",
            lambda **kwargs: evidence.append(kwargs) if evidence is not None else None,
        ),
        (authoring_runtime_validation, "_freeze_certified_bundle", lambda *args: None),
        (process_runtime, "ProcessRuntimeProvider", Provider),
        (hosted_entrypoint, "ProcessWorldFactory", Factory),
        (certification, "GenericHarnessArtifactStore", Store),
        (contract, "AgentContract", _StubAgentContract),
        (
            tool_certification,
            "certify_tool_inventory",
            lambda *args, **kwargs: (
                certified.append(kwargs) if certified is not None else None,
                SimpleNamespace(tools=[], external_driver_blockers=[]),
            )[1],
        ),
        (
            action_certification,
            "certify_actions",
            lambda *args, **kwargs: SimpleNamespace(actions=[]),
        ),
        (bundle_author_v2, "author_bundle_v2", author_bundle),
        (process_preflight, "preflight_bundle", lambda *args, **kwargs: None),
        (
            outbound,
            "load_capabilities",
            lambda *, unlink: SimpleNamespace(attempt_id="test", expires_at=None),
        ),
        (source_data_invariants, "author_invariants", no_invariants),
        (source_data_invariants, "check_invariants", no_invariants),
        (scenario_source, "load_scenarios", lambda bundle, *, defer_execution: scenario_list),
    ):
        monkeypatch.setattr(module, name, value)
    job = SimpleNamespace(
        **{
            "agent": SimpleNamespace(secret_refs={}),
            "scenario_count": len(scenario_list),
            "seed": 0,
            "runtime": SimpleNamespace(cpu_units=4, memory_mb=8192),
            "metadata": {"generic_harness_v1": True},
            **(job_fields or {}),
        }
    )

    assert asyncio.run(
        validate_once(
            job,
            tmp_path,
            authoring,
            secrets_path=original,
            provider_metadata=provider_metadata,
        )
    ) == len(scenario_list)
    return clones


@pytest.mark.parametrize(
    "prior, provider_runs_tools",
    [
        ({"provider_lifecycle": {"type": "vapi"}}, True),
        ({"provider_import": {"type": "retell"}}, True),
        ({"provider_connect_only": {"connector": "vapi"}}, True),
        # An HTTP agent connected as it is keeps its own tools, as its build read it.
        ({"provider_connect_only": {"connector": "http"}}, False),
    ],
)
def test_a_certify_seals_the_prior_provider_records_before_its_evidence_and_keeps_who_runs_the_tools(
    tmp_path, monkeypatch, prior, provider_runs_tools
):
    from fi.alk.harness import authoring_runtime_validation

    monkeypatch.setattr(
        authoring_runtime_validation,
        "_reseal_bundle_manifest",
        lambda bundle, *, metadata_updates: SimpleNamespace(
            digest="sha256:resealed", metadata=dict(metadata_updates)
        ),
    )
    certified: list = []
    evidence: list = []

    _validate_with_stubs(
        tmp_path,
        monkeypatch,
        certified=certified,
        evidence=evidence,
        provider_metadata=prior,
    )

    assert [call["external_provider"] for call in certified] == [provider_runs_tools]
    # The evidence, which the certificate is issued from, is written for the bundle that holds the records.
    assert [call["manifest"].metadata for call in evidence] == [prior]


def test_a_connect_only_provider_certify_seals_its_prior_record_before_its_evidence(
    tmp_path, monkeypatch
):
    from fi.alk.harness import authoring_runtime_validation
    from fi.alk.harness.job import ProviderExecutionMode, SourceKind

    monkeypatch.setattr(
        authoring_runtime_validation,
        "_reseal_bundle_manifest",
        lambda bundle, *, metadata_updates: SimpleNamespace(
            digest="sha256:resealed", metadata=dict(metadata_updates)
        ),
    )
    prior = {"provider_connect_only": {"connector": "retell"}}
    evidence: list = []

    _validate_with_stubs(
        tmp_path,
        monkeypatch,
        evidence=evidence,
        provider_metadata=prior,
        job_fields={
            "source": SimpleNamespace(kind=SourceKind.PROVIDER),
            "agent": SimpleNamespace(
                secret_refs={},
                connector="retell",
                mode=ProviderExecutionMode.CONNECT_ONLY,
            ),
        },
    )

    assert [call["external_provider"] for call in evidence] == [True]
    assert [call["manifest"].metadata for call in evidence] == [prior]


def test_a_build_whose_live_proof_crashes_leaves_its_cases_unplayed(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation, live_proof, scenario_tools

    async def crash(**kwargs):
        raise RuntimeError("seed/seed_failed (world-db): Permission denied")

    monkeypatch.setattr(authoring_runtime_validation, "play_this_attempt", crash)
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda root: [SimpleNamespace(scenario_key="a", name="a")])

    _validate_with_stubs(tmp_path, monkeypatch)

    # Not one case was played live: the offline proof reads each unplayed, never kept as written on assumed steps.
    assert live_proof.load_unplayed(tmp_path / "authoring") == {
        "a": "RuntimeError: seed/seed_failed (world-db): Permission denied"
    }


def test_database_clone_checks_use_the_lane_count(tmp_path, monkeypatch):
    clones = _validate_with_stubs(tmp_path, monkeypatch)

    assert sorted(set(clones)) == ["lane0", "lane1", "lane2"]


def test_drivable_tools_error_warns_and_does_not_fail_validation(tmp_path, monkeypatch, caplog):
    import logging
    from fi.alk.harness import authoring_entrypoint, authoring_runtime_validation, tool_certification

    recorded = []
    real_outcome = authoring_runtime_validation.ValidationOutcome

    def _capture(count, drivable=None):
        outcome = real_outcome(count, drivable)
        recorded.append(outcome)
        return outcome

    def _boom(*args, **kwargs):
        raise RuntimeError("toolbox probe failed")

    monkeypatch.setattr(authoring_runtime_validation, "ValidationOutcome", _capture)
    monkeypatch.setattr(tool_certification, "drivable_tools", _boom)
    with caplog.at_level(logging.WARNING):
        clones = _validate_with_stubs(tmp_path, monkeypatch)

    assert sorted(set(clones)) == ["lane0", "lane1", "lane2"]
    assert len(recorded) == 1
    assert recorded[0].drivable is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    stale = tmp_path / "authoring" / authoring_entrypoint.RL_SERVE_FILE
    stale.write_text('{"stale": true}\n', encoding="utf-8")
    authoring_entrypoint._write_rl_serve_data(tmp_path / "authoring", recorded[0].drivable)
    assert not stale.exists()


def test_in_place_setup_check_failure_logs_and_retries_with_full_restart(
    tmp_path, monkeypatch, capsys
):
    reset_calls: list[bool] = []
    failed_once = {"done": False}

    def on_reset(*args, keep_processes=False, **kwargs):
        reset_calls.append(bool(keep_processes))
        if keep_processes and not failed_once["done"]:
            failed_once["done"] = True
            raise RuntimeError("database is being accessed by other users")

    _validate_with_stubs(
        tmp_path, monkeypatch, allow_db_clones=False, on_reset=on_reset
    )

    out = capsys.readouterr().out
    assert (
        "runtime validation: in-place check failed, retrying with a full restart: "
        "RuntimeError: database is being accessed by other users"
    ) in out
    # First in-place setup reset raised, immediately retried with keep_processes=False.
    first_true = reset_calls.index(True)
    assert reset_calls[first_true + 1] is False


def _chat_scenarios(count: int = 3, *, requires_tool_evidence: bool) -> list:
    return [
        SimpleNamespace(
            scenario_key=f"s{i}",
            scenario_id=f"id-{i}",
            source_scenario_key=None,
            requires_tool_evidence=requires_tool_evidence,
            setup=lambda world: None,
            ready=lambda world: True,
        )
        for i in range(count)
    ]


def _chat_ingress_error(message: str, *, phase: str = "runtime"):
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.job import HarnessStage

    return RuntimeValidationError(
        phase,
        message,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                component="chat_readiness",
                code="chat_ingress_failed",
                message=message,
            ),
        ),
    )


def _validate_chat_with_stubs(
    tmp_path,
    monkeypatch,
    *,
    scenarios,
    workflow_probe,
    ingress_probe,
    uncovered_tools,
    on_reset,
):
    from fi.alk.harness import (
        authoring_runtime_validation,
        call_runner,
        chat_call_runner,
        chat_readiness,
        tool_routing,
    )

    monkeypatch.setenv("ALK_VALIDATION_RESET_IN_PLACE", "1")
    for module, name, value in (
        (chat_readiness, "probe_chat_workflow", workflow_probe),
        (chat_readiness, "probe_chat_ingress", ingress_probe),
        (chat_call_runner, "_scenario_document", lambda bundle, key: {"scenario_key": key}),
        (chat_call_runner, "_with_scenario_edits", lambda doc, metadata, key: doc),
        (chat_call_runner, "_tools", lambda contract: ()),
        (
            authoring_runtime_validation,
            "_representative_chat_candidates",
            lambda items, bundle, **_kwargs: list(items),
        ),
        (authoring_runtime_validation, "_readiness_probe_timeout_and_headers", lambda *args: (1.0, None)),
        (authoring_runtime_validation, "_generic_candidate_hash", lambda *args: "sha256:cand"),
        (call_runner, "collect_file_tool_calls", lambda runtime: ()),
        (tool_routing, "world_call_log", lambda runtime, since: ()),
        (tool_routing, "record_tool_routing", lambda *args, **kwargs: None),
        (tool_routing, "request_uncovered_tools", uncovered_tools),
    ):
        monkeypatch.setattr(module, name, value)

    return _validate_with_stubs(
        tmp_path,
        monkeypatch,
        modality="chat",
        runtime=SimpleNamespace(
            interface=SimpleNamespace(kind="http", include_tools=False),
            source_subfolder=None,
            workdir=None,
        ),
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8000")},
        scenarios=scenarios,
        allow_db_clones=False,
        on_reset=on_reset,
    )


@pytest.mark.parametrize("requires_tool_evidence", [True, False])
def test_chat_probe_runs_against_a_restarted_agent_after_setup_check(
    tmp_path, monkeypatch, requires_tool_evidence
):
    state: dict[str, object] = {"pool_dead": False, "events": []}

    def on_reset(*args, keep_processes=False, **kwargs):
        state["events"].append(("reset", bool(keep_processes)))
        # In-place Postgres template reset terminates active backends under a live agent process.
        state["pool_dead"] = bool(keep_processes)

    async def agent_call(**kwargs):
        state["events"].append(("probe", None))
        if state["pool_dead"]:
            raise _chat_ingress_error(
                "AdminShutdown: terminating connection due to administrator command"
            )

    _validate_chat_with_stubs(
        tmp_path,
        monkeypatch,
        scenarios=_chat_scenarios(requires_tool_evidence=requires_tool_evidence),
        workflow_probe=agent_call,
        ingress_probe=agent_call,
        uncovered_tools=agent_call,
        on_reset=on_reset,
    )

    events = state["events"]
    first_probe_idx = next(i for i, (kind, _) in enumerate(events) if kind == "probe")
    assert events[first_probe_idx - 1] == ("reset", False)
    # Scenario setup walk after the chat probe still uses in-place resets for speed.
    assert ("reset", True) in events[first_probe_idx + 1 :]


def test_chat_workflow_probe_retry_restarts_the_agent_once_per_candidate(
    tmp_path, monkeypatch
):
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError

    state: dict[str, object] = {"pool_dead": False, "events": [], "probed": []}

    def on_reset(*args, keep_processes=False, **kwargs):
        state["events"].append(("reset", bool(keep_processes)))
        state["pool_dead"] = bool(keep_processes)

    async def workflow_probe(**kwargs):
        key = kwargs["scenario"].scenario_key
        state["probed"].append(key)
        state["events"].append(("probe", key))
        if state["pool_dead"]:
            raise _chat_ingress_error(
                "AdminShutdown: terminating connection due to administrator command"
            )
        if len(state["probed"]) == 1:
            raise _chat_ingress_error("first candidate failed", phase="environment")

    async def unexpected_ingress_probe(**kwargs):
        raise AssertionError("ingress probe not expected")

    async def uncovered_tools(**kwargs):
        if state["pool_dead"]:
            raise RuntimeValidationError("runtime", "AdminShutdown")

    _validate_chat_with_stubs(
        tmp_path,
        monkeypatch,
        scenarios=_chat_scenarios(requires_tool_evidence=True),
        workflow_probe=workflow_probe,
        ingress_probe=unexpected_ingress_probe,
        uncovered_tools=uncovered_tools,
        on_reset=on_reset,
    )

    assert state["probed"] == ["s0", "s1"]
    events = state["events"]
    p0 = events.index(("probe", "s0"))
    p1 = events.index(("probe", "s1"))
    between = events[p0 + 1 : p1]
    assert between == [("reset", False)]


@pytest.mark.parametrize("requires_tool_evidence", [True, False])
def test_chat_probe_fails_fast_when_full_restart_leaves_runtime_unhealthy(
    tmp_path, monkeypatch, requires_tool_evidence
):
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
    from fi.alk.harness.job import HarnessStage
    from fi.alk.harness.process_runtime import RuntimeState

    resets = {"count": 0}
    called = []

    def on_reset(rt, *args, keep_processes=False, **kwargs):
        resets["count"] += 1
        rt.state = RuntimeState.UNHEALTHY

    async def unexpected_probe(**kwargs):
        called.append(kwargs)
        raise AssertionError("probe should not run when restarted runtime is unhealthy")

    with pytest.raises(
        RuntimeValidationError, match="s0: agent did not become healthy after restart"
    ) as exc_info:
        _validate_chat_with_stubs(
            tmp_path,
            monkeypatch,
            scenarios=_chat_scenarios(requires_tool_evidence=requires_tool_evidence),
            workflow_probe=unexpected_probe,
            ingress_probe=unexpected_probe,
            uncovered_tools=unexpected_probe,
            on_reset=on_reset,
        )

    assert resets["count"] == 1
    assert not called
    assert exc_info.value.phase == "runtime"
    assert [(d.stage, d.code) for d in exc_info.value.diagnostics] == [
        (HarnessStage.BUILDING_ENVIRONMENT, "process_dependency_timeout")
    ]


def test_certify_reset_unhealthy_propagates_schema_change_cause(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness.job import FailureCause
    from fi.alk.harness.process_runtime import RuntimeState

    def on_reset(rt, *args, keep_processes=False, **kwargs):
        rt.state = RuntimeState.UNHEALTHY
        rt.unhealthy_cause = FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED

    async def unexpected_probe(**kwargs):
        raise AssertionError("probe should not run when restarted runtime is unhealthy")

    with pytest.raises(
        RuntimeValidationError, match="s0: agent did not become healthy after restart"
    ) as exc_info:
        _validate_chat_with_stubs(
            tmp_path,
            monkeypatch,
            scenarios=_chat_scenarios(requires_tool_evidence=False),
            workflow_probe=unexpected_probe,
            ingress_probe=unexpected_probe,
            uncovered_tools=unexpected_probe,
            on_reset=on_reset,
        )

    assert exc_info.value.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


@pytest.mark.parametrize(
    ("project", "reads"),
    [
        (None, "agents/a"),
        ("agents/a/pyproject.toml", "agents/a"),
        ("agents/pyproject.toml", "agents"),
        ("pyproject.toml", "."),
    ],
)
def test_voice_certification_reads_what_the_folder_can_import(
    tmp_path, monkeypatch, project, reads
):
    (tmp_path / "agents" / "a").mkdir(parents=True)
    if project:
        (tmp_path / project).write_text("[project]\nname='x'\nversion='0'\n")
    from fi.alk.harness.contract import Runtime

    folder = Runtime(source_subfolder="agents/a", workdir="agents/a")
    certified: list = []

    _validate_with_stubs(tmp_path, monkeypatch, runtime=folder, certified=certified)

    assert [call["source"] for call in certified] == [(tmp_path / reads).resolve()]


def test_voice_certification_reads_the_whole_source_without_a_folder(tmp_path, monkeypatch):
    certified: list = []

    _validate_with_stubs(tmp_path, monkeypatch, certified=certified)

    assert [call["source"] for call in certified] == [tmp_path]


def test_javascript_certification_keeps_subfolder_even_with_root_pyproject(tmp_path, monkeypatch):
    (tmp_path / "apps" / "server").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='polyglot'\nversion='0'\n")
    from fi.alk.harness.contract import Runtime

    folder = Runtime(language="node", source_subfolder="apps/server", workdir="apps/server")
    certified: list = []

    _validate_with_stubs(tmp_path, monkeypatch, runtime=folder, certified=certified)

    assert [call["source"] for call in certified] == [(tmp_path / "apps" / "server").resolve()]


def _stub_local_validation(tmp_path, monkeypatch, check_invariants, fixed_user=False):
    """validate_once's collaborators for a local run of one scenario; returns its arguments."""
    from fi.alk.harness import (
        bundle_author_v2,
        hosted_entrypoint,
        outbound,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
    )

    monkeypatch.setenv("ALK_FIXED_SANDBOX_USER", "1" if fixed_user else "0")
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()

    monkeypatch.setattr(
        outbound,
        "load_capabilities",
        lambda **_kwargs: pytest.fail(
            "local validation must not load hosted capabilities"
        ),
    )

    class Provider:
        def __init__(self, **kwargs):
            expected = (
                process_runtime.fixed_sandbox_user_resolver
                if fixed_user
                else process_runtime.default_user_resolver
            )
            assert kwargs["user_resolver"] is expected
            assert kwargs["public_url_resolver"] is None
            assert kwargs["provider_attempt_id"] is None
            assert kwargs["provider_expires_at"] is None

        async def provision(self, *_args, **_kwargs):
            return [SimpleNamespace(endpoints={}, world_index=0)]

        async def reset(self, *_args, **_kwargs):
            return None

        async def close(self, **_kwargs):
            return None

    class World:
        def read_only(self):
            return self

    class Factory:
        def __init__(self, _work, _bundle):
            pass

        async def create(self, *_args, **_kwargs):
            return World()

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", Factory)
    monkeypatch.setattr(
        bundle_author_v2,
        "author_bundle_v2",
        lambda **_kwargs: SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            )
        ),
    )
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *_a, **_k: None)
    monkeypatch.setattr(
        scenario_source,
        "load_scenarios",
        lambda _bundle, *, defer_execution: [
            SimpleNamespace(
                scenario_key="one",
                setup=lambda _world: None,
                ready=lambda _world: True,
            )
        ],
    )

    async def author_invariants(*_args, **_kwargs):
        return []

    monkeypatch.setattr(source_data_invariants, "author_invariants", author_invariants)
    monkeypatch.setattr(source_data_invariants, "check_invariants", check_invariants)
    job = SimpleNamespace(
        source=SimpleNamespace(kind=None),
        agent=SimpleNamespace(secret_refs={}),
        metadata={},
        scenario_count=1,
        seed=0,
    )
    return job, authoring, secrets


@pytest.mark.parametrize("fixed_user", [False, True])
def test_local_runtime_validation_does_not_require_hosted_capabilities(
    tmp_path, monkeypatch, fixed_user
):
    async def check_invariants(*_args, **_kwargs):
        return None

    job, authoring, secrets = _stub_local_validation(
        tmp_path, monkeypatch, check_invariants, fixed_user
    )

    assert (
        asyncio.run(
            validate_once(
                job,
                tmp_path,
                authoring,
                secrets_path=secrets,
                local_runtime=True,
            )
        )
        == 1
    )


@pytest.mark.parametrize("certify_only", [True, False])
@pytest.mark.parametrize(
    ("violated_at", "phase"), [(None, "environment"), ("one", "scenarios")]
)
def test_certify_only_rejects_a_violated_invariant_with_a_typed_diagnostic(
    tmp_path, monkeypatch, certify_only, violated_at, phase
):
    async def check_invariants(*_args, scenario_key=None, **_kwargs):
        if scenario_key == violated_at:
            raise ValueError("Source data invariants failed:\n- 'wallets' failed")

    job, authoring, secrets = _stub_local_validation(
        tmp_path, monkeypatch, check_invariants
    )

    with pytest.raises(RuntimeValidationError) as raised:
        asyncio.run(
            validate_once(
                job,
                tmp_path,
                authoring,
                secrets_path=secrets,
                local_runtime=True,
                reuse_invariants_only=certify_only,
            )
        )

    assert raised.value.phase == phase
    assert "Source data invariants failed" in str(raised.value)
    assert [item.code for item in raised.value.diagnostics] == (
        ["source_data_invariant_violated"] if certify_only else []
    )


@pytest.mark.parametrize("preserve_authored", [False, True])
def test_reviewed_validation_does_not_rewrite_pre_run_sessions(tmp_path, monkeypatch, preserve_authored):
    from fi.alk.harness import pre_run

    async def check_invariants(*args, **kwargs):
        return None

    job, authoring, secrets = _stub_local_validation(tmp_path, monkeypatch, check_invariants)
    refreshed = []

    async def refresh(root):
        refreshed.append(root)

    monkeypatch.setattr(pre_run, "refresh_stale", refresh)
    assert asyncio.run(validate_once(
        job, tmp_path, authoring, secrets_path=secrets,
        local_runtime=True, preserve_authored=preserve_authored,
    )) == 1
    assert refreshed == ([] if preserve_authored else [authoring])


def test_connect_only_provider_repair_preserves_external_runtime_mode(
    tmp_path, monkeypatch
):
    from fi.alk.harness import cli

    attempts = 0
    observed = []

    async def validate(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeValidationError("environment", "repair me")
        return 1

    async def build(args):
        observed.append(args.external_runtime)
        return 0

    async def scenarios(_args):
        pytest.fail("an environment repair must not rewrite scenarios")

    monkeypatch.setattr(cli, "_build", build)
    monkeypatch.setattr(cli, "_scenarios", scenarios)
    job = HarnessJob(
        job_id="job-provider",
        run_id="run-provider",
        execution="hosted",
        source={"kind": "provider"},
        agent={
            "connector": "retell",
            "mode": "connect_only",
            "config": {"agent_id": "agent_test"},
        },
        scenario_count=1,
        runtime={"isolation": "dedicated_vm"},
    )

    asyncio.run(validate_and_repair(job, tmp_path, tmp_path, validate=validate))
    assert observed == [True]


@pytest.mark.parametrize("status", (400, 401, 403, 404))
def test_provider_lifecycle_definitive_rejection_is_source_owned(status):
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_lifecycle/spawn_failed (agent): "
            f"provider_provision_failed: HTTP Error {status}: rejected",
        )
    )

    assert diagnostic.code == "external_service_request_rejected"
    assert diagnostic.owner.value == "source"
    assert diagnostic.retryable is False
    assert diagnostic.stage is HarnessStage.CONNECTING_AGENT


@pytest.mark.parametrize(
    "detail",
    (
        "HTTP Error 429: rate limited",
        "HTTP Error 503: unavailable",
        "ClientConnectorDNSError: name resolution failed",
    ),
)
def test_provider_lifecycle_transient_failure_is_retryable_infrastructure(detail):
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_lifecycle/spawn_failed (agent): " + detail,
        )
    )

    assert diagnostic.code == "external_service_unavailable"
    assert diagnostic.owner.value == "infrastructure"
    assert diagnostic.retryable is True
    assert diagnostic.stage is HarnessStage.CONNECTING_AGENT


@pytest.mark.parametrize("status", (400, 401, 403, 404))
def test_provider_import_definitive_rejection_is_source_owned(status):
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_import/spawn_failed: "
            f'provider_api_error: POST returned HTTP {status}: '
            '{"status":"error","message":"API key does not have the required scope: Agent.Write"}',
        )
    )

    assert diagnostic.code == "external_service_request_rejected"
    assert diagnostic.owner.value == "source"
    assert diagnostic.retryable is False
    assert diagnostic.stage is HarnessStage.CONNECTING_AGENT


@pytest.mark.parametrize(
    "detail",
    (
        "provider_api_error: POST returned HTTP 408: request timeout",
        "provider_api_error: POST returned HTTP 429: rate limited",
        "provider_api_error: POST returned HTTP 500: internal server error",
        "provider_api_error: POST returned HTTP 503: unavailable",
        "provider_api_unavailable: POST URLError: temporary failure",
        "provider_api_unavailable: POST ConnectionResetError: peer reset",
    ),
)
def test_provider_import_transient_failure_is_retryable_infrastructure(detail):
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_import/spawn_failed: " + detail,
        )
    )

    assert diagnostic.code == "external_service_unavailable"
    assert diagnostic.owner.value == "infrastructure"
    assert diagnostic.retryable is True
    assert diagnostic.stage is HarnessStage.CONNECTING_AGENT


def test_provider_import_status_ignores_quoted_status_in_response_body():
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_import/spawn_failed: "
            'provider_api_error: POST returned HTTP 503: '
            '{"message":"provider_api_error: GET returned HTTP 404"}',
        )
    )

    assert diagnostic.code == "external_service_unavailable"
    assert diagnostic.owner.value == "infrastructure"
    assert diagnostic.retryable is True
    assert diagnostic.stage is HarnessStage.CONNECTING_AGENT


def test_provider_import_tool_name_with_timeout_is_not_misclassified_as_unavailable():
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_import/spawn_failed: "
            "provider_tool_implementation_missing: vapi tool 'extend_timeout' is not declared",
        )
    )

    assert diagnostic.code == "generated_setup_invalid"
    assert diagnostic.stage is HarnessStage.VALIDATING_ENVIRONMENT


@pytest.mark.parametrize(
    "detail",
    (
        "HTTP Error 503: unavailable\nretrying...\nHTTP Error 403: forbidden",
        "HTTP Error 401: Unauthorized\ncleanup: HTTP Error 502: Bad Gateway",
        "HTTP Error 429: rate limited\nretrying...\nHTTP Error 403: forbidden",
    ),
)
def test_provider_lifecycle_definitive_4xx_wins_over_transient_status(detail):
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "environment",
            "ProcessRuntimeError: provider_lifecycle/spawn_failed (agent): " + detail,
        )
    )

    assert diagnostic.code == "external_service_request_rejected"
    assert diagnostic.owner.value == "source"
    assert diagnostic.retryable is False
    assert diagnostic.stage is HarnessStage.CONNECTING_AGENT


@pytest.mark.parametrize(
    "detail",
    (
        "GeneratedRuntimeError: generated_runtime_component_ambiguous",
        "BundleAuthorError: generated_runtime_extra_omitted: sdk/pyproject.toml requires cloud",
        "ProcessRuntimeError: no runnable shipped entrypoint was identified",
        "docker build failed while installing dependencies",
        "agent process exited before readiness probe passed",
    ),
)
def test_runtime_construction_failure_routes_to_runtime_plan_repair(detail):
    diagnostic = _fallback_diagnostic(RuntimeValidationError("environment", detail))

    assert diagnostic.code == "generated_runtime_plan_invalid"
    assert diagnostic.owner.value == "authoring"
    assert diagnostic.repair_strategy == "inspect_repository_and_revise_runtime_plan"


def test_unknown_pre_provision_failure_routes_to_generic_runtime_inspection():
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError("runtime", "an unfamiliar framework launcher failed")
    )

    assert diagnostic.code == "generated_runtime_plan_invalid"
    assert diagnostic.owner.value == "authoring"


def test_generic_validation_applies_runtime_plan_patch_and_revalidates(tmp_path):
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname='agent'\nversion='1'\n")
    (source / "server.py").write_text("print('server')\n")
    contract = AgentContract(agent="example", runtime=Runtime(language="python"))
    (authoring / "contract.json").write_text(
        contract.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="runtime_validation",
        code="generated_runtime_plan_invalid",
        message="no runnable shipped entrypoint was identified",
    )
    calls = []

    async def validate(*_args):
        calls.append("validate")
        current = AgentContract.model_validate_json(
            (authoring / "contract.json").read_text(encoding="utf-8")
        )
        if not current.runtime or not current.runtime.command:
            raise RuntimeValidationError(
                "environment", "entrypoint missing", diagnostics=(diagnostic,)
            )
        return 1

    async def repair(phase, _guidance):
        assert phase == "environment"
        calls.append("repair")
        return RuntimePlanPatch(
            base_contract_hash=_contract_hash(contract),
            runtime=Runtime(
                language="python",
                command=["python", "server.py"],
                interface={"kind": "http", "port": 8080, "path": "/chat"},
            ),
            evidence_paths=("pyproject.toml", "server.py"),
            diagnostic_codes=("generated_runtime_plan_invalid",),
            summary="Use the repository's server entrypoint.",
        )

    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    asyncio.run(
        validate_and_repair(job, source, authoring, validate=validate, repair=repair)
    )

    repaired = AgentContract.model_validate_json(
        (authoring / "contract.json").read_text(encoding="utf-8")
    )
    assert repaired.runtime.command == ["python", "server.py"]
    assert calls == ["validate", "repair", "validate"]
    assert (authoring / "generic-harness" / "runtime-plan-repair-1.json").is_file()


def test_default_generic_repair_dispatches_unknown_runtime_to_repository_inspection(
    tmp_path, monkeypatch
):
    from fi.alk.harness import runtime_repair

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname='agent'\nversion='1'\n")
    (source / "worker.py").write_text("print('worker')\n")
    contract = AgentContract(agent="unknown-framework", runtime=Runtime())
    (authoring / "contract.json").write_text(
        contract.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="runtime_validation",
        code="generated_runtime_plan_invalid",
        message="unfamiliar launcher",
    )
    inspected = []

    async def inspect(
        source_root,
        current_contract,
        diagnostics,
        *,
        guidance="",
        available_secret_aliases=frozenset(),
        allow_ingress_repair=False,
    ):
        assert "Preserve the submitted identifiers." in guidance
        assert "require_tool_workflow" in guidance
        inspected.append((source_root, current_contract.agent, diagnostics[0].code))
        return RuntimePlanPatch(
            base_contract_hash=_contract_hash(current_contract),
            runtime=Runtime(
                language="python",
                command=["python", "worker.py"],
                interface={"kind": "command", "protocol": "fi.alk"},
            ),
            evidence_paths=("pyproject.toml", "worker.py"),
            diagnostic_codes=("generated_runtime_plan_invalid",),
            summary="Use the discovered worker entrypoint.",
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)

    async def validate(*_args):
        current = AgentContract.model_validate_json(
            (authoring / "contract.json").read_text(encoding="utf-8")
        )
        if not current.runtime or not current.runtime.command:
            raise RuntimeValidationError(
                "runtime", "unfamiliar launcher", diagnostics=(diagnostic,)
            )
        return 1

    job = HarnessJob(
        job_id="repair",
        run_id="repair",
        execution="local",
        source={"kind": "local_repository", "local_path": str(source)},
        agent={"connector": "auto"},
        metadata={"generic_harness_v1": True},
        guidance=["Preserve the submitted identifiers."],
        require_tool_workflow=True,
    )
    asyncio.run(validate_and_repair(job, source, authoring, validate=validate))

    assert inspected == [
        (source, "unknown-framework", "generated_runtime_plan_invalid")
    ]


def test_a_store_only_reset_is_offered_only_where_nothing_needs_respawning() -> None:
    from fi.alk.harness.process_runtime import _stores_reset_in_place

    class _Store:
        def __init__(self, strategy):
            self.baseline = type("B", (), {"strategy": strategy})()

    class _Manifest:
        def __init__(self, strategies):
            self.seed = (
                type("S", (), {"stores": [_Store(one) for one in strategies]})()
                if strategies is not None
                else None
            )

    from fi.alk.harness.process_runtime import BaselineStrategy

    assert _stores_reset_in_place(_Manifest([BaselineStrategy.TEMPLATE_DATABASE]))
    mixed = [BaselineStrategy.TEMPLATE_DATABASE, BaselineStrategy.DATADIR_COPY]
    assert not _stores_reset_in_place(_Manifest(mixed))
    assert not _stores_reset_in_place(_Manifest([]))
    assert not _stores_reset_in_place(_Manifest(None))


def test_declared_invariants_survive_a_review_that_forgot_to_finish(
    tmp_path, monkeypatch
) -> None:
    import sqlite3

    import fi.alk.harness.source_data_invariants as invariants

    source = tmp_path / "source"
    source.mkdir()
    (source / "lookup.py").write_text("return records[alias.target]\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    database = sqlite3.connect(":memory:", check_same_thread=False)
    database.execute("CREATE TABLE aliases (target TEXT)")

    class World:
        def query(self, sql):
            return database.execute(sql).fetchall()

    class Stage:
        def __init__(self, spec, **kwargs):
            self.tools = {
                tool.name: tool.handler for tool in spec.servers["source_data"].tools
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def say(self, *args):
            await self.tools["declare_invariant"](
                {
                    "name": "aliases resolve",
                    "violations_sql": "SELECT target FROM aliases",
                    "evidence": [
                        {"path": "lookup.py", "quote": "return records[alias.target]"}
                    ],
                }
            )

    monkeypatch.setattr(invariants, "Stage", Stage)
    checks = asyncio.run(invariants.author_invariants(source, authoring, World()))
    assert [check["name"] for check in checks] == ["aliases resolve"]


def test_setup_check_keys_change_only_with_what_a_check_depends_on(tmp_path):
    bundle = tmp_path / "bundle"
    for name in ("a", "b"):
        (bundle / "scenarios" / name).mkdir(parents=True)
        (bundle / "scenarios" / name / "setup.py").write_text(f"# {name}\n")
    (bundle / "seed").mkdir()
    (bundle / "seed" / "rows.sql").write_text("insert 1;\n")
    (bundle / "manifest.json").write_text("{}")

    def keys(invariants=(), baseline="sha256:0"):
        return _setup_check_keys(bundle, list(invariants), baseline)

    first = keys()
    assert len(set(first)) == 2
    (bundle / "manifest.json").write_text('{"digest": "new"}')
    assert keys() == first
    (bundle / "scenarios" / "b" / "setup.py").write_text("# b changed\n")
    changed = keys()
    assert changed[0] == first[0] and changed[1] != first[1]
    assert not set(keys([{"name": "x"}])) & set(changed)
    assert not set(keys(baseline="sha256:1")) & set(changed)
    (bundle / "seed" / "rows.sql").write_text("insert 2;\n")
    assert not set(keys()) & set(changed)


def test_rejected_scenario_repair_is_undone_and_repaired_again(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import scenario_repair, scenario_tools

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    suite = {"value": "original"}
    restored = []
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda path: suite["value"])
    monkeypatch.setattr(
        scenario_tools,
        "write_scenarios",
        lambda scenarios, path: (
            restored.append(scenarios) or suite.update(value=scenarios)
        ),
    )

    def certify(before, after, **kwargs):
        if after == "weakened":
            raise ValueError("scenario_repair_weakened_checks: s1: check")
        return scenario_repair.ScenarioRepairReceipt.model_construct()

    monkeypatch.setattr(scenario_repair, "certify_scenario_repair", certify)
    monkeypatch.setattr(
        GenericHarnessArtifactStore, "write_scenario_repair", lambda *a, **k: None
    )
    attempts = iter(["weakened", "fixed"])
    guidance_seen = []

    async def repair(phase, guidance):
        assert phase == "scenarios"
        guidance_seen.append(guidance)
        suite["value"] = next(attempts)
        (authoring / "scenarios.txt").write_text(suite["value"], encoding="utf-8")
        return 0

    validations = []

    async def validate(*args):
        validations.append(suite["value"])
        if len(validations) == 1:
            raise RuntimeValidationError("scenarios", "bad setup")
        return 3

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=3)
    asyncio.run(
        validate_and_repair(job, source, authoring, validate=validate, repair=repair)
    )

    assert restored == ["original"]
    assert len(guidance_seen) == 2
    assert "scenario_repair_weakened_checks" in guidance_seen[1]
    assert validations == ["original", "fixed"]


def test_scenario_repair_rejected_every_time_keeps_the_original_failure(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import scenario_repair, scenario_tools

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    suite = {"value": "original"}
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda path: suite["value"])
    monkeypatch.setattr(
        scenario_tools,
        "write_scenarios",
        lambda scenarios, path: suite.update(value=scenarios),
    )

    def certify(before, after, **kwargs):
        raise ValueError("scenario_repair_weakened_checks: s1: check")

    monkeypatch.setattr(scenario_repair, "certify_scenario_repair", certify)
    repairs = []

    async def repair(phase, guidance):
        repairs.append(guidance)
        suite["value"] = "weakened"
        return 0

    async def validate(*args):
        raise RuntimeValidationError("scenarios", "bad setup")

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=3)
    with pytest.raises(ValueError, match="scenario_repair_weakened_checks"):
        asyncio.run(
            validate_and_repair(
                job, source, authoring, validate=validate, repair=repair
            )
        )
    assert len(repairs) == RepairBudgets().scenario_patches + 1
    assert suite["value"] == "original"


@pytest.mark.parametrize(
    "declared_kind,legacy_world,expected_storage_repair",
    [
        (None, True, True),
        ("postgres", True, False),
        (None, False, False),
        ("filesystem", False, False),
    ],
)
@pytest.mark.parametrize("candidate_kind", ["filesystem", None, ""])
def test_missing_storage_routes_to_understanding_only_when_metadata_can_help(
    tmp_path,
    monkeypatch,
    declared_kind,
    legacy_world,
    expected_storage_repair,
    candidate_kind,
):
    from fi.alk.harness import cli, runtime_repair
    from fi.alk.harness.bundle_author_v2 import (
        BundleAuthorError,
        _generic_postgres_seed_artifacts,
    )

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    staging = tmp_path / "staging"
    source.mkdir()
    authoring.mkdir()
    (staging / "seed").mkdir(parents=True)
    (source / "notes.py").write_text(
        "from pathlib import Path\ndef read_note(name):\n"
        '    return (Path("workspace") / name).read_text()\n'
    )
    contract = AgentContract(
        agent="note-reader",
        tools=[{"name": "read_note", "args": ["name"]}],
        runtime=Runtime(execution="native", command=["python", "notes.py"]),
        data_store={"kind": declared_kind} if declared_kind else None,
    )
    contract_path = authoring / "contract.json"
    contract_path.write_text(contract.model_dump_json())
    if legacy_world:
        with sqlite3.connect(authoring / "world.sqlite") as connection:
            connection.execute("CREATE TABLE task_state (id TEXT PRIMARY KEY)")
    else:
        (authoring / "generic-harness").mkdir()
        (authoring / "generic-harness" / "world-ir.json").write_text("{}")
    calls = []

    async def understand(args):
        calls.append(Path(args.out))
        assert args.path == str(source)
        assert "Keep the note identifiers." in "\n".join(args.guidance)
        candidate = contract.model_dump()
        candidate["data_store"] = (
            {"kind": candidate_kind} if candidate_kind is not None else None
        )
        candidate["agent"] = "must-not-be-promoted"
        Path(args.out, "contract.json").write_text(json.dumps(candidate))
        return 0

    async def unexpected_runtime_repair(*args, **kwargs):
        pytest.fail("storage failure incorrectly dispatched to runtime repair")

    monkeypatch.setattr(
        runtime_repair, "request_runtime_plan_patch", unexpected_runtime_repair
    )
    monkeypatch.setattr(cli, "_understand", understand)

    async def validate(*_args):
        try:
            _generic_postgres_seed_artifacts(
                authoring,
                staging,
                source=source,
                contract=json.loads(contract_path.read_text()),
                prefix="",
            )
        except BundleAuthorError as exc:
            raise RuntimeValidationError(
                "runtime", f"{type(exc).__name__}: {exc}"
            ) from exc
        return 1

    job = HarnessJob(
        job_id="storage-repair",
        run_id="storage-repair",
        execution="local",
        source={"kind": "local_repository", "local_path": str(source)},
        agent={"connector": "auto"},
        metadata={"generic_harness_v1": True},
        guidance=["Keep the note identifiers."],
    )
    if expected_storage_repair and not candidate_kind:
        with pytest.raises(RuntimeValidationError):
            asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
        assert AgentContract.model_validate_json(contract_path.read_text()) == contract
        assert len(calls) == 1 and not calls[0].exists()
    elif expected_storage_repair:
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
        expected = contract.model_dump()
        expected["data_store"] = AgentContract(
            agent="note-reader", data_store={"kind": "filesystem"}
        ).data_store.model_dump()
        assert json.loads(contract_path.read_text()) == expected
        assert len(calls) == 1 and not calls[0].exists()
    else:
        error = None
        try:
            asyncio.run(validate(job, source, authoring))
        except RuntimeValidationError as exc:
            error = exc
        assert error is not None
        diagnostic = _fallback_diagnostic(error, authoring=authoring)
        assert diagnostic.code != "generated_storage_declaration_missing"
        assert not calls
        assert AgentContract.model_validate_json(contract_path.read_text()) == contract


@pytest.mark.parametrize(
    "prefix,storage_repair",
    [
        ("", True),
        ("BundleAuthorError: ", True),
        ("OtherError: ", False),
        ("BundleAuthorError: BundleAuthorError: ", False),
    ],
)
def test_storage_diagnostic_accepts_only_known_exception_wrapper(
    tmp_path, prefix, storage_repair
):
    (tmp_path / "world.sqlite").touch()
    (tmp_path / "contract.json").write_text('{"data_store": null}')
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError(
            "runtime",
            prefix
            + "generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found",
        ),
        authoring=tmp_path,
    )
    assert (
        diagnostic.code == "generated_storage_declaration_missing"
    ) is storage_repair


@pytest.mark.parametrize("repair_result", [None, 0, 1])
def test_dependency_investigation_rejects_untyped_repair_results(
    tmp_path, repair_result
):
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="application failed",
    )
    calls = []

    async def validate(*_args):
        calls.append("validate")
        raise RuntimeValidationError(
            "environment", "application failed", diagnostics=(diagnostic,)
        )

    async def repair(*_args):
        calls.append("repair")
        return repair_result

    with pytest.raises(RuntimeValidationError, match="application failed"):
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                repair=repair,
            )
        )
    assert calls == ["validate", "repair"]


def test_runtime_repairs_leave_budget_for_real_chat_setup(tmp_path):
    source, authoring = tmp_path / "source", tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    controller = RepairController(
        RepairBudgets(
            compiler_candidates=0,
            environment_patches=1,
            scenario_patches=0,
            infrastructure_retries_per_candidate=0,
        )
    )
    attempts = []

    async def validate(*args):
        attempts.append(len(attempts))
        if len(attempts) <= 5:
            phase = "runtime" if len(attempts) <= 4 else "environment"
            raise RuntimeValidationError(
                phase,
                "setup incomplete",
                diagnostics=[
                    HarnessDiagnostic.create(
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="test",
                        code="ready_condition_invalid",
                        message="setup incomplete",
                    ),
                ],
            )
        return 1

    async def repair(*args):
        (authoring / "contract.json").write_text(json.dumps({"attempt": len(attempts)}))
        return 0

    asyncio.run(
        validate_and_repair(
            SimpleNamespace(metadata={"generic_harness_v1": True}),
            source,
            authoring,
            validate=validate,
            repair=repair,
            controller=controller,
        )
    )
    assert len(attempts) == 6
    assert controller.history.runtime_patches_used == 4
    assert controller.history.environment_patches_used == 1
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


@pytest.mark.parametrize("readiness_only", [False, True])
def test_repair_exception_preserves_runtime_failure_without_secret_text(
    tmp_path, capsys, readiness_only
):
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="missing value",
    )
    original = RuntimeValidationError(
        "environment", "invalid runtime", diagnostics=(diagnostic,)
    )

    class LlmCallsLimitExceededError(Exception):
        pass

    async def validate(*args):
        raise original

    async def repair(*args):
        raise LlmCallsLimitExceededError("private-secret-token")

    with pytest.raises(RuntimeValidationError) as caught:
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                repair=repair,
                readiness_only=readiness_only,
            )
        )
    assert caught.value is original
    history_path = (
        authoring
        / "generic-harness"
        / ("readiness-repair-history.json" if readiness_only else "repair-history.json")
    )
    history = json.loads(history_path.read_text())
    assert len(history["results"]) == 1
    result = history["results"][0]
    assert result["outcome"] == "failed"
    assert result["after_candidate_hash"] == result["before_candidate_hash"]
    output = capsys.readouterr().out
    assert "LlmCallsLimitExceededError" in output
    assert "private-secret-token" not in output + history_path.read_text() + str(
        caught.value
    )
    assert caught.value.__suppress_context__


def test_repair_cancellation_is_not_reclassified(tmp_path):
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="missing value",
    )

    async def validate(*args):
        raise RuntimeValidationError(
            "environment", "invalid", diagnostics=(diagnostic,)
        )

    async def repair(*args):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                repair=repair,
            )
        )
    history = json.loads(
        (authoring / "generic-harness/repair-history.json").read_text()
    )
    assert history["results"] == []


@pytest.mark.parametrize("readiness_only", [False, True])
def test_default_validator_is_resolved_at_call_time(
    tmp_path, monkeypatch, readiness_only
):
    from fi.alk.harness import authoring_runtime_validation as validation

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    calls = []

    async def replacement(job, source, authoring, **kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(validation, "validate_once", replacement)
    asyncio.run(
        validation.validate_and_repair(
            SimpleNamespace(metadata={"generic_harness_v1": True}),
            source,
            authoring,
            readiness_only=readiness_only,
        )
    )
    assert calls == ([{"readiness_only": True}] if readiness_only else [{}])


@pytest.mark.parametrize("compile_failure", [False, True])
def test_startup_failure_preserves_redacted_process_logs_for_repair(
    tmp_path, monkeypatch, compile_failure
):
    from fi.alk.harness import bundle_author_v2, process_preflight, process_runtime

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text('{"KEY":"private-startup-token"}')
    logs = authoring / "generic-harness" / "process-logs"
    logs.mkdir(parents=True)
    (logs / "previous.log").write_text("stale failure must not be reused")
    started = []

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, **kwargs):
            started.append(True)
            raise process_runtime.ProcessRuntimeError(
                "depends_on", "depends_on_timeout", "readiness probe timed out"
            )

        async def close(self, **kwargs):
            if started:
                (logs / ("worlds-w0-agent-" + "a" * 32 + ".log")).write_text(
                    "API Server: aiohttp not installed\nprivate-startup-token\n"
                )

    def compile_bundle(**kwargs):
        if compile_failure:
            raise ValueError("compiler rejected candidate")
        return SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
                control_service="agent",
            )
        )

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *a, **k: None)
    job = SimpleNamespace(agent=SimpleNamespace(secret_refs={}))
    with pytest.raises(RuntimeValidationError) as caught:
        asyncio.run(
            validate_once(
                job,
                tmp_path,
                authoring,
                secrets_path=secrets,
                local_runtime=True,
            )
        )
    failure = caught.value
    assert failure.phase == "runtime"
    if compile_failure:
        assert "compiler rejected candidate" in str(failure)
        assert not failure.process_evidence
        assert not failure.target_process_evidence
    else:
        assert "readiness probe timed out" in str(failure)
        for evidence in (failure.process_evidence, failure.target_process_evidence):
            assert "aiohttp not installed" in evidence
            assert "private-startup-token" not in evidence
            assert "stale failure" not in evidence


def test_startup_failure_masks_the_sources_listed_files_in_both_process_logs(
    tmp_path, monkeypatch
):
    from fi.alk.harness import bundle_author_v2, process_preflight, process_runtime

    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("DB_PASSWORD=canary-source-password-7781\nPORT=8080\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text('{"KEY":"private-startup-token"}')
    logs = authoring / "generic-harness" / "process-logs"
    logs.mkdir(parents=True)
    started = []

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, **kwargs):
            started.append(True)
            raise process_runtime.ProcessRuntimeError(
                "depends_on", "depends_on_timeout", "readiness probe timed out"
            )

        async def close(self, **kwargs):
            (logs / ("worlds-w0-agent-" + "a" * 32 + ".log")).write_text(
                "connecting with canary-source-password-7781 on port 8080\n"
            )

    def compile_bundle(**kwargs):
        return SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
                control_service="agent",
            )
        )

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *a, **k: None)
    job = SimpleNamespace(agent=SimpleNamespace(secret_refs={}))
    with pytest.raises(RuntimeValidationError) as caught:
        asyncio.run(
            validate_once(job, source, authoring, secrets_path=secrets, local_runtime=True)
        )
    for evidence in (caught.value.process_evidence, caught.value.target_process_evidence):
        assert "connecting with <redacted> on port 8080" in evidence
        assert "canary-source-password-7781" not in evidence


@pytest.mark.parametrize("readiness_only", [False, True])
def test_ingress_repair_capability_is_private_and_revalidates_candidate(
    tmp_path, monkeypatch, readiness_only
):
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.contract import RuntimeInterface

    source = tmp_path / "source"
    source.mkdir()
    (source / "cli.py").write_text("from agent import interactive\ninteractive()\n")
    (source / "server.py").write_text("from agent import chat\nROUTE = '/chat'\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="same-agent",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "cli.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    path = authoring / "contract.json"
    path.write_text(contract.model_dump_json())
    calls = []
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="selected CLI did not return a chat response",
    )

    async def validate(*args):
        current = AgentContract.model_validate_json(path.read_text())
        calls.append(("validate", current.runtime.command))
        if current.runtime.interface.kind == "command":
            raise RuntimeValidationError(
                "environment", "wrong ingress", diagnostics=(diagnostic,)
            )
        return 1

    async def inspect(
        root, current, diagnostics, *, allow_ingress_repair=False, **kwargs
    ):
        calls.append(("capability", allow_ingress_repair))
        return RuntimePlanPatch(
            mode="chat_ingress",
            base_contract_hash=_contract_hash(current),
            runtime=current.runtime.model_copy(
                update={
                    "command": ["python", "server.py"],
                    "interface": RuntimeInterface(
                        kind="http", protocol="fi.alk", port=8080, path="/chat"
                    ),
                }
            ),
            evidence_paths=("cli.py", "server.py"),
            diagnostic_codes=("chat_ingress_failed",),
            summary="Correct the source-backed ingress declaration",
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
    job = SimpleNamespace(metadata={"generic_harness_v1": True})
    run = validate_and_repair(
        job, source, authoring, validate=validate, readiness_only=readiness_only
    )
    if readiness_only:
        asyncio.run(run)
        assert calls == [
            ("validate", ["python", "cli.py"]),
            ("capability", True),
            ("validate", ["python", "server.py"]),
        ]
        patch = json.loads(
            (authoring / "generic-harness/runtime-plan-repair-1.json").read_text()
        )
        assert patch["mode"] == "chat_ingress"
    else:
        with pytest.raises(ValueError, match="ingress_repair_not_allowed"):
            asyncio.run(run)
        assert calls == [("validate", ["python", "cli.py"]), ("capability", False)]
        assert AgentContract.model_validate_json(path.read_text()) == contract


def test_ingress_repair_replays_same_private_chat_over_http(tmp_path, monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.chat_readiness import probe_chat_ingress
    from fi.alk.harness.contract import RuntimeInterface

    source = tmp_path / "source"
    source.mkdir()
    (source / "cli.py").write_text("def interactive():\n    return ''\n")
    server_source = source / "server.py"
    server_source.write_text("""import json
from http.server import BaseHTTPRequestHandler
requests = []
def chat(message):
    return str(sum(int(value) for value in message.split()))
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        requests.append((self.path, request))
        content = chat(request['new_message']['content']) if self.path == '/chat' else ''
        body = json.dumps({'content': content}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
""")
    namespace = {}
    exec(compile(server_source.read_text(), str(server_source), "exec"), namespace)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), namespace["Handler"])
    except PermissionError:
        pytest.skip("loopback listener unavailable in this sandbox")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        authoring = tmp_path / "authoring"
        authoring.mkdir()
        contract = AgentContract(
            agent="fixture-agent",
            runtime=Runtime(
                language="python",
                execution="native",
                command=["python", "cli.py"],
                interface=RuntimeInterface(kind="command", protocol="fi.alk"),
            ),
        )
        path = authoring / "contract.json"
        path.write_text(contract.model_dump_json())
        source_before = {entry.name: entry.read_bytes() for entry in source.iterdir()}
        tools = [
            {
                "name": "calculate",
                "description": "Add numbers",
                "parameters": {"type": "object"},
            }
        ]
        endpoint = f"http://127.0.0.1:{server.server_port}"

        async def validate(*args):
            current = AgentContract.model_validate_json(path.read_text())
            await probe_chat_ingress(
                interface=current.runtime.interface,
                endpoint=endpoint,
                opening_message="2 3",
                authoring=authoring,
                candidate_hash=_contract_hash(current),
                bundle_digest="sha256:" + "0" * 64,
                secret_values={},
                redaction_values={},
                tools=tools,
                scenario_key="private-same-request",
                timeout=5,
            )
            return 1

        async def inspect(
            root, current, diagnostics, *, allow_ingress_repair=False, **kwargs
        ):
            assert allow_ingress_repair
            assert {item.code for item in diagnostics} == {"chat_ingress_failed"}
            return RuntimePlanPatch(
                mode="chat_ingress",
                base_contract_hash=_contract_hash(current),
                runtime=current.runtime.model_copy(
                    update={
                        "command": ["python", "server.py"],
                        "interface": RuntimeInterface(
                            kind="http",
                            protocol="fi.alk",
                            port=server.server_port,
                            path="/chat",
                        ),
                    }
                ),
                evidence_paths=("cli.py", "server.py"),
                diagnostic_codes=("chat_ingress_failed",),
                summary="Use the source HTTP handler for the same private conversation",
            )

        monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                readiness_only=True,
            )
        )
        requests = namespace["requests"]
        assert [route for route, _ in requests] == ["/invoke", "/chat"]
        assert (
            requests[0][1]["messages"]
            == requests[1][1]["messages"]
            == [{"role": "user", "content": "2 3"}]
        )
        assert requests[0][1]["tools"] == requests[1][1]["tools"] == tools
        assert {
            entry.name: entry.read_bytes() for entry in source.iterdir()
        } == source_before
        receipts = [
            json.loads(item.read_text())
            for item in (authoring / "generic-harness/chat-readiness").glob("*.json")
        ]
        assert sorted(item["status"] for item in receipts) == ["failed", "passed"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_startup_failure_withholds_both_process_logs_when_the_masks_cannot_be_built(
    tmp_path, monkeypatch
):
    from fi.alk.harness import bundle_author_v2, process_diagnostics, process_preflight, process_runtime

    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("DB_PASSWORD=canary-source-password-7782\nPORT=8080\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text('{"KEY":"private-startup-token"}')
    logs = authoring / "generic-harness" / "process-logs"
    logs.mkdir(parents=True)

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, **kwargs):
            raise process_runtime.ProcessRuntimeError(
                "depends_on", "depends_on_timeout", "readiness probe timed out"
            )

        async def close(self, **kwargs):
            (logs / ("worlds-w0-agent-" + "a" * 32 + ".log")).write_text(
                "connecting with canary-source-password-7782 on port 8080\n"
            )

    def compile_bundle(**kwargs):
        return SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
                control_service="agent",
            )
        )

    def unreadable(root):
        raise OSError("cannot scan")

    monkeypatch.setattr(process_diagnostics, "source_secret_masks", unreadable)
    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *a, **k: None)
    job = SimpleNamespace(agent=SimpleNamespace(secret_refs={}))
    with pytest.raises(RuntimeValidationError) as caught:
        asyncio.run(
            validate_once(job, source, authoring, secrets_path=secrets, local_runtime=True)
        )
    assert caught.value.process_evidence == ""
    assert caught.value.target_process_evidence == ""


def test_the_repair_gets_no_evidence_when_the_masks_cannot_be_built(tmp_path, monkeypatch):
    from fi.alk.harness import process_diagnostics

    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("DB_PASSWORD=canary-source-password-7783\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    calls = []

    def unreadable(root):
        raise OSError("cannot scan")

    monkeypatch.setattr(process_diagnostics, "source_secret_masks", unreadable)

    async def validate(*args):
        calls.append("validate")
        if len(calls) == 1:
            error = RuntimeValidationError(
                "environment", "login failed for canary-source-password-7783"
            )
            error.process_evidence = "agent.log\nusing canary-source-password-7783\n"
            raise error
        return 10

    seen = []

    async def repair(phase, guidance):
        seen.append(guidance)
        return 0

    asyncio.run(
        validate_and_repair(None, source, authoring, validate=validate, repair=repair)
    )
    assert seen and "canary-source-password-7783" not in seen[0]
    assert "agent.log" not in seen[0] and "login failed" not in seen[0]
    assert "evidence was withheld" in seen[0]


def test_typed_diagnostics_are_masked_before_the_plan_patch_briefing_is_built(
    tmp_path, monkeypatch
):
    from fi.alk.harness import runtime_repair

    value = "canary-typed-diagnostic-8841"
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / ".env").write_text(f"DB_PASSWORD={value}\nPORT=8080\n")
    (source / "pyproject.toml").write_text("[project]\nname='agent'\nversion='1'\n")
    contract = AgentContract(agent="unknown-framework", runtime=Runtime())
    (authoring / "contract.json").write_text(
        contract.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="runtime_validation",
        code="generated_runtime_plan_invalid",
        message=f"agent exited: auth failed for {value} on 8080",
        evidence_refs=(f"log: password {value}",),
    )
    briefings = []

    class CapturingStage:
        def __init__(self, spec, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def say(self, briefing, *, on_event=None):
            briefings.append(briefing)

    monkeypatch.setattr(runtime_repair, "Stage", CapturingStage)
    attempts = []

    async def validate(*_args):
        attempts.append(1)
        if len(attempts) > 1:
            return 1
        raise RuntimeValidationError("runtime", "launcher", diagnostics=(diagnostic,))

    job = HarnessJob(
        job_id="repair",
        run_id="repair",
        execution="local",
        source={"kind": "local_repository", "local_path": str(source)},
        agent={"connector": "auto"},
        metadata={"generic_harness_v1": True},
        guidance=[],
        require_tool_workflow=True,
    )
    with pytest.raises(RuntimeValidationError):
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate, repair=None))
    assert briefings, "the plan-patch route was not reached"
    assert value not in briefings[0]
    assert "auth failed for <redacted> on 8080" in briefings[0]


def test_typed_diagnostics_carry_the_codes_only_when_the_masks_cannot_be_built():
    from fi.alk.harness.authoring_runtime_validation import _mask_diagnostics

    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="runtime_validation",
        code="generated_runtime_plan_invalid",
        message="auth failed for canary-codes-only-8842",
        evidence_refs=("ref canary-codes-only-8842",),
    )
    (withheld,) = _mask_diagnostics((diagnostic,), None)
    assert withheld.code == "generated_runtime_plan_invalid"
    assert "canary-codes-only-8842" not in withheld.model_dump_json()
    assert withheld.evidence_refs == ()
    (masked,) = _mask_diagnostics((diagnostic,), frozenset({"canary-codes-only-8842"}))
    assert "canary-codes-only-8842" not in masked.model_dump_json()


def test_a_value_straddling_the_diagnostic_cut_is_masked_before_it_is_cut(tmp_path):
    value = "canary-straddle-guidance-8843"
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text(f"DB_PASSWORD={value}\n")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    calls = []

    async def validate(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeValidationError("environment", "x" * 3990 + value + " tail")
        return 10

    seen = []

    async def repair(phase, guidance):
        seen.append(guidance)
        return 0

    asyncio.run(
        validate_and_repair(None, source, authoring, validate=validate, repair=repair)
    )
    assert seen and value[:10] not in seen[0]
    assert "<redacted>" in seen[0]


def _counted_mask_walks(monkeypatch, *, fails=False):
    from fi.alk.harness import process_diagnostics

    real = process_diagnostics.source_secret_masks
    walks = []

    def counted(root):
        walks.append(root)
        if fails:
            raise OSError("a listed file is too large to mask")
        return real(root)

    monkeypatch.setattr(process_diagnostics, "source_secret_masks", counted)
    return walks


def test_one_failed_attempt_walks_the_source_once(tmp_path, monkeypatch):
    # The repair never changes the source, so its listed files are walked once per run.
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / ".env").write_text("DB_PASSWORD=canary-walk-once-0091\n")
    walks = _counted_mask_walks(monkeypatch)
    calls = []

    async def validate(*args):
        calls.append("validate")
        if len(calls) == 1:
            raise RuntimeValidationError("environment", "failed with canary-walk-once-0091")
        return 10

    async def repair(phase, guidance):
        assert "canary-walk-once-0091" not in guidance
        return 0

    asyncio.run(validate_and_repair(None, source, authoring, validate=validate, repair=repair))
    assert len(walks) == 1


def test_each_run_walks_the_source_afresh(tmp_path, monkeypatch):
    # The masks are kept for one run only: a later run reads the source as it is then.
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    walks = _counted_mask_walks(monkeypatch)
    seen = []

    def run():
        calls = []

        async def validate(*args):
            calls.append("validate")
            if len(calls) == 1:
                raise RuntimeValidationError("environment", "failed with canary-later-0093")
            return 10

        async def repair(phase, guidance):
            seen.append(guidance)
            return 0

        asyncio.run(validate_and_repair(None, source, authoring, validate=validate, repair=repair))

    run()
    (source / ".env").write_text("LATER_PASSWORD=canary-later-0093\n")
    run()
    assert len(walks) == 2
    assert "canary-later-0093" not in seen[-1]


def test_a_failed_mask_walk_is_logged_once_and_the_evidence_is_withheld(
    tmp_path, monkeypatch, caplog
):
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    walks = _counted_mask_walks(monkeypatch, fails=True)
    calls = []
    seen = []

    async def validate(*args):
        calls.append("validate")
        if len(calls) <= 2:
            raise RuntimeValidationError("environment", "failed")
        return 10

    async def repair(phase, guidance):
        seen.append(guidance)
        return 0

    with caplog.at_level("WARNING"):
        asyncio.run(
            validate_and_repair(None, source, authoring, validate=validate, repair=repair)
        )
    assert len(walks) == 1
    assert all(guidance.startswith("The diagnostic evidence was withheld.") for guidance in seen)
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "OSError" in warnings[0].getMessage()


def test_the_scenario_retry_guidance_is_masked(tmp_path, monkeypatch):
    # The rejection text added on a retry comes from a check of the repaired scenarios, not from
    # masked evidence: only the repair's own mask keeps a listed value out of it.
    from fi.alk.harness import scenario_repair, scenario_tools

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / ".env").write_text("API_KEY=canary-retry-secret-0042\n")
    monkeypatch.setattr(scenario_tools, "load_scenarios", lambda _authoring: [])
    monkeypatch.setattr(scenario_tools, "write_scenarios", lambda *_args: None)

    def rejects(*_args, **_kwargs):
        raise ValueError("scenario 1 sets canary-retry-secret-0042")

    monkeypatch.setattr(scenario_repair, "certify_scenario_repair", rejects)
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="test",
        code="ready_condition_invalid",
        message="ready condition invalid",
    )

    async def validate(*args):
        raise RuntimeValidationError("scenarios", "invalid", diagnostics=(diagnostic,))

    seen = []

    async def repair(phase, guidance):
        seen.append(guidance)
        return 0

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    with pytest.raises(ValueError):
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate, repair=repair))
    assert len(seen) >= 2
    assert "rejected and undone" in seen[1]
    assert all("canary-retry-secret-0042" not in guidance for guidance in seen)
    assert "<redacted>" in seen[1]


def test_the_storage_repair_masks_the_contract_it_adds(tmp_path, monkeypatch):
    # The storage repair adds the saved contract after the repair's own mask; a contract can
    # quote the source, so the contract is masked too.
    from fi.alk.harness import cli

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / ".env").write_text("API_KEY=canary-contract-secret-77\n")
    contract = AgentContract(agent="canary-contract-secret-77", runtime=Runtime(language="python"))
    (authoring / "contract.json").write_text(contract.model_dump_json(indent=2) + "\n")
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="runtime_validation",
        code="generated_storage_declaration_missing",
        message="no storage declared",
    )
    seen = []

    async def understand(args):
        seen.extend(args.guidance)
        return 1

    monkeypatch.setattr(cli, "_understand", understand)

    async def validate(*_args):
        raise RuntimeValidationError("environment", "no storage", diagnostics=(diagnostic,))

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    with pytest.raises(RuntimeValidationError):
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert seen
    assert all("canary-contract-secret-77" not in text for text in seen)


@pytest.mark.parametrize("readiness_only", [False, True])
def test_stale_pre_run_sessions_are_written_again_before_the_bundle_is_compiled(tmp_path, monkeypatch, readiness_only):
    from fi.alk.harness import bundle_author_v2, pre_run

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}")
    order = []

    async def refresh(root, write=None):
        order.append(("refresh", root))
        return []

    def compile_bundle(**kwargs):
        order.append(("compile", None))
        raise ValueError("stop after the compile")

    monkeypatch.setattr(pre_run, "refresh_stale", refresh)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    job = SimpleNamespace(agent=SimpleNamespace(secret_refs={}))
    with pytest.raises(RuntimeValidationError):
        asyncio.run(
            validate_once(job, tmp_path, authoring, secrets_path=secrets, local_runtime=True,
                          readiness_only=readiness_only)
        )
    # A readiness probe seals nothing to keep, so nothing is written for it.
    if readiness_only:
        assert not any(step == "refresh" for step, _ in order)
    else:
        assert order == [("refresh", authoring), ("compile", None)]


def test_a_pre_run_session_its_model_could_not_write_fails_validation_before_the_compile(tmp_path, monkeypatch):
    from fi.alk.harness import bundle_author_v2, pre_run
    from fi.alk.harness.actor_model import ActorModelFailed

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}")
    compiled = []

    async def refresh(root, write=None):
        raise ActorModelFailed("model route answered 429")

    def compile_bundle(**kwargs):
        compiled.append(kwargs)
        raise AssertionError("a bundle was compiled from a pre-run session that was not written")

    monkeypatch.setattr(pre_run, "refresh_stale", refresh)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    job = SimpleNamespace(agent=SimpleNamespace(secret_refs={}))
    with pytest.raises(RuntimeValidationError) as failed:
        asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=secrets, local_runtime=True))
    assert "ActorModelFailed" in str(failed.value)
    assert compiled == []


def _door_manifest(*users_by_name):
    return SimpleNamespace(
        provenance=SimpleNamespace(source_digest="a" * 64),
        digest="sha256:" + "d" * 64,
        processes=[
            SimpleNamespace(name=name, user=SimpleNamespace(value=user)) for name, user in users_by_name
        ],
    )


@pytest.mark.parametrize(
    ("mode", "processes", "door_user"),
    [
        # Per-user isolation with the tool proxy in front of a tools service.
        ("per_user", [("agent", "svc-agent"), ("tools-api", "svc-tools"), ("tool-proxy", "svc-tools")], "svc-tools"),
        # The in-process door of an agent that runs its own tools; the harness ran every process as itself.
        ("fixed_user", [("agent", "svc-agent"), ("world-door", "svc-tools")], "svc-tools"),
        # No door at all (an agent with no tools service and nothing to bind).
        ("fixed_user", [("agent", "svc-agent")], None),
        # Door processes that disagree name no one user.
        ("per_user", [("tool-proxy", "svc-tools"), ("world-door", "svc-agent")], None),
        # The MCP Toolbox is a door too.
        ("per_user", [("agent", "svc-agent"), ("mcp-toolbox", "svc-door")], "svc-door"),
    ],
    ids=["per-user-proxy", "fixed-user-in-process-door", "no-door", "door-users-disagree", "mcp-toolbox-door"],
)
def test_runtime_evidence_records_how_processes_ran_and_the_door_user(
    tmp_path, monkeypatch, mode, processes, door_user
) -> None:
    from fi.alk.harness import certification, privilege

    captured = {}

    class Store:
        def __init__(self, _root):
            pass

        def write_runtime_evidence(self, evidence):
            captured["evidence"] = evidence

        def write_tool_certification(self, _report):
            pass

        def write_action_certification(self, _report):
            pass

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", Store)
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode(mode))
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")

    _write_runtime_evidence(
        job=SimpleNamespace(),
        authoring=authoring,
        manifest=_door_manifest(*processes),
        count=1,
        external_provider=True,
        tool_report=SimpleNamespace(certified_or_runtime_only=0, total=0),
        action_report=SimpleNamespace(certified=0, executable=0, total=0),
        reset_equivalence=CheckStatus.NOT_APPLICABLE,
        world_isolation=CheckStatus.NOT_APPLICABLE,
        chat_ingress=CheckStatus.NOT_APPLICABLE,
    )

    evidence = captured["evidence"]
    assert (evidence.process_isolation, evidence.door_user) == (mode, door_user)


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "evidence-from-before"])
def test_certificate_carries_the_isolation_the_runtime_recorded(tmp_path, recorded) -> None:
    authoring = tmp_path / "authoring"
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    digest = "sha256:" + "a" * 64
    store.write_runtime_evidence(
        RuntimeValidationEvidence(
            source_digest=digest,
            source_schema_hash=digest,
            world_ir_hash=digest,
            compiler_version="compiler-v1",
            bundle_digest=digest,
            contract_hash=digest,
            scenario_set_hash=digest,
            checks=CertificationChecks(static=CheckStatus.PASSED),
            **({"process_isolation": "per_user", "door_user": "svc-tools"} if recorded else {}),
        )
    )
    controller = RepairController()
    controller.decide(CandidateObservation(candidate_hash=digest, phase=RepairPhase.ENVIRONMENT))

    _write_generic_certificate(SimpleNamespace(source=None, metadata={}), authoring, controller.history)

    runtime = json.loads(store.read_certification().model_dump_json())["runtime"]
    if recorded:
        assert (runtime["process_isolation"], runtime["door_user"]) == ("per_user", "svc-tools")
    else:
        # An older runtime's evidence says nothing about isolation; the certificate does not guess.
        assert "process_isolation" not in runtime and "door_user" not in runtime



def _held_loop(
    tmp_path,
    monkeypatch,
    held_rounds,
    *,
    rewrites=True,
    budgets=None,
    asked=None,
    deadline_at=None,
    repair_sleep=0.0,
    scenario_count=0,
):
    """A generic validation that passes every time, with `held_rounds` lists of held cases read after each pass."""
    from fi.alk.harness import authoring_runtime_validation as module

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    reads = list(held_rounds)
    def read(root, budget=300):
        if asked is not None:
            asked.append(budget)
        held = reads.pop(0) if reads else {}
        if isinstance(held, tuple):
            return held
        return held, {"runnable": 0, "cases": len(held), "held": {}}

    monkeypatch.setattr(module, "read_held", read)
    calls, guidance = [], []

    async def validate(*args):
        calls.append("validate")
        return 1

    async def repair(phase, text, *more, **options):
        guidance.append((phase, text))
        if repair_sleep:
            (authoring / "sub_goals.json").write_text("{}", encoding="utf-8")  # a half-made change
            await asyncio.sleep(repair_sleep)
        if rewrites:
            # A check added to a shared sub-goal: the catalogue changes, no scenario file does.
            (authoring / "sub_goals.json").write_text(json.dumps({"n": len(guidance)}), encoding="utf-8")
        return 0

    controller = RepairController(budgets or RepairBudgets())
    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=scenario_count)
    asyncio.run(
        validate_and_repair(
            job, source, authoring, validate=validate, repair=repair, controller=controller, deadline_at=deadline_at
        )
    )
    return calls, guidance, controller


def test_a_case_the_live_proof_holds_goes_back_to_the_writer_and_is_validated_again(tmp_path, monkeypatch):
    held = {"refund-refused-outside-window": "the checks pass a wrong behaviour: it called issue_refund"}
    calls, guidance, controller = _held_loop(tmp_path, monkeypatch, [held, {}])

    assert calls == ["validate", "validate"]
    assert [phase for phase, _ in guidance] == ["scenarios"]
    assert "refund-refused-outside-window: the checks pass a wrong behaviour: it called issue_refund" in guidance[0][1]
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


def test_cases_still_held_after_the_bounded_rewrites_are_kept_held_and_the_build_passes(tmp_path, monkeypatch):
    rounds = RepairBudgets().held_case_rounds
    held = {"case": "negative_control_passed"}
    calls, guidance, controller = _held_loop(tmp_path, monkeypatch, [held] * (rounds + 3))

    assert len(guidance) == rounds == 3
    assert calls == ["validate"] * (rounds + 1)
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


def test_a_rewrite_that_changes_nothing_is_not_validated_again(tmp_path, monkeypatch):
    calls, guidance, controller = _held_loop(tmp_path, monkeypatch, [{"case": "unchecked"}], rewrites=False)

    assert calls == ["validate"] and len(guidance) == 1
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


_STRICT = "def check(world, calls):\n    return None if any(c.name == 'lookup' and c.ok for c in calls) else 'not looked up'\n"
_LOOSE = "def check(world, calls):\n    return None\n"


def _two_cases(tmp_path):
    """A suite where one case passed (`kept`) and one was held (`held`); both name `looked_up`."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.scenario import Scenario, Step
    from fi.alk.harness.scenario_tools import write_scenarios

    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="looked_up", what="looked it up", check=_STRICT),
            SubGoal(name="refused", what="refused it", check=_STRICT.replace("not looked up", "not refused")),
        ]
    )
    save_catalogue(catalogue, tmp_path)

    def case(name, goals):
        solution = [Step(tool="lookup", arguments={"id": "1"}, fixed={"id": "the caller"})]
        return Scenario(name=name, use_case="u", instruction="i", tests="t", fixture={"origin": "seed"},
                        solution=solution, sub_goals=goals)

    write_scenarios([case("kept", ["looked_up"]), case("held", ["looked_up", "refused"])], tmp_path, catalogue)
    return tmp_path


def _rewrite(root, edit):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.catalogue import load_catalogue, save_catalogue

    from fi.alk.harness.scenario_tools import load_scenarios, write_scenarios

    async def repair(phase, text):
        catalogue = load_catalogue(root)
        edit(catalogue)
        save_catalogue(catalogue, root)
        # As add_sub_goal does: every scenario naming a changed sub-goal has its check rewritten in its folder.
        write_scenarios(load_scenarios(root), root, catalogue)
        return 0

    return asyncio.run(module._rewrite_held_cases({"held": "negative_control_passed"}, root, repair=repair,
                                                  guidance="", expected_count=2))


def test_a_rewrite_that_loosens_a_check_a_passing_case_relies_on_is_put_back(tmp_path):
    from fi.alk.harness.catalogue import SubGoal, load_catalogue

    root = _two_cases(tmp_path)
    kept_folder = {p.name: p.read_bytes() for p in (root / "scenarios").rglob("*") if p.is_file() and "kept" in str(p)}
    assert any(_STRICT.encode() in body for body in kept_folder.values())

    def edit(catalogue):
        for goal in catalogue.sub_goals:
            goal.check = _LOOSE  # loosens the shared check and rewrites the held-only one
        catalogue.sub_goals.append(SubGoal(name="no_refund", what="no refund", check=_STRICT))

    assert _rewrite(root, edit) is True
    checks = {goal.name: goal.check for goal in load_catalogue(root).sub_goals}
    assert checks["looked_up"] == _STRICT  # put back: `kept` names it
    assert checks["refused"] == _LOOSE and "no_refund" in checks  # held-only edit and new sub-goal stay
    assert {p.name: p.read_bytes() for p in (root / "scenarios").rglob("*") if p.is_file() and "kept" in str(p)} == (
        kept_folder
    )


def test_a_rewrite_that_only_loosens_a_shared_check_changes_nothing(tmp_path):
    from fi.alk.harness.catalogue import load_catalogue

    root = _two_cases(tmp_path)
    before = (root / "sub_goals.json").read_bytes()

    def edit(catalogue):
        catalogue.sub_goals[0].check = _LOOSE

    assert _rewrite(root, edit) is False
    assert (root / "sub_goals.json").read_bytes() == before
    assert load_catalogue(root).sub_goals[0].check == _STRICT


def test_a_certify_only_validation_never_reads_or_hands_back_held_cases(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module

    def unread(root, budget=300):
        raise AssertionError("certify-only must not prove the suite again for held cases")

    monkeypatch.setattr(module, "read_held", unread)
    budgets = RepairBudgets(compiler_candidates=0, environment_patches=0, scenario_patches=0)
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")
    calls = []

    async def validate(*args):
        calls.append("validate")
        return 1

    async def refuse(phase, text, *more, **options):
        raise RuntimeValidationError(phase, "Certify-only does not repair")

    controller = RepairController(budgets)
    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=0)
    asyncio.run(validate_and_repair(job, source, authoring, validate=validate, repair=refuse, controller=controller))
    assert calls == ["validate"]
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


def test_a_rewrite_that_edits_a_passing_case_s_own_data_is_put_back(tmp_path):
    from fi.alk.harness.catalogue import SubGoal

    root = _two_cases(tmp_path)
    folder = next(p for p in (root / "scenarios").iterdir() if p.is_dir() and "kept" in p.name)
    kept = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    def edit(catalogue):
        # Weakens the passing case without touching a check: another reference value, and a stray file.
        body = json.loads((folder / "scenario.json").read_text(encoding="utf-8"))
        body["solution"][0]["arguments"]["id"] = "2"
        (folder / "scenario.json").write_text(json.dumps(body), encoding="utf-8")
        (folder / "extra.txt").write_text("x", encoding="utf-8")
        catalogue.sub_goals.append(SubGoal(name="no_refund", what="no refund", check=_STRICT))

    assert _rewrite(root, edit) is True  # the new sub-goal stays
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == kept


def test_a_rewrite_that_only_edits_a_passing_case_changes_nothing(tmp_path):
    root = _two_cases(tmp_path)
    folder = next(p for p in (root / "scenarios").iterdir() if p.is_dir() and "kept" in p.name)

    def edit(catalogue):
        body = json.loads((folder / "scenario.json").read_text(encoding="utf-8"))
        body["tests"] = "anything"
        (folder / "scenario.json").write_text(json.dumps(body), encoding="utf-8")

    assert _rewrite(root, edit) is False


def test_a_spent_time_budget_never_reads_or_hands_back_held_cases(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_HELD_CASE_REPAIR_SECONDS", "0")
    asked = []
    calls, guidance, controller = _held_loop(
        tmp_path,
        monkeypatch,
        [{"case": "unchecked"}],
        budgets=RepairBudgets(),
        asked=asked,
    )
    # Not even the proof that finds held cases runs.
    assert asked == [] and calls == ["validate"] and guidance == []
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


def test_a_writer_that_outruns_the_time_budget_is_stopped_and_its_changes_undone(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module

    root = _two_cases(tmp_path)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    async def slow(phase, text):
        (root / "sub_goals.json").write_text("{}", encoding="utf-8")  # a half-made change
        next(p for p in (root / "scenarios").iterdir() if p.is_dir()).joinpath("draft.txt").write_text("x")
        await asyncio.sleep(30)
        return 0

    started = asyncio.get_event_loop_policy().new_event_loop()
    try:
        rewritten = started.run_until_complete(
            module._rewrite_held_cases(
                {"held": "unchecked"}, root, repair=slow, guidance="", expected_count=2, seconds=0.2
            )
        )
    finally:
        started.close()
    assert rewritten is False
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert after == before


def test_the_held_case_rounds_stop_when_their_time_budget_runs_out(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module

    clock = iter(float(n) * 100 for n in range(1000))
    monkeypatch.setattr(module, "_held_clock", lambda: next(clock))
    held = {"case": "negative_control_passed"}
    # Each read of the clock moves 100 s on: one round fits in 250 s, a second never starts.
    monkeypatch.setenv("ALK_HELD_CASE_REPAIR_SECONDS", "250")
    calls, guidance, controller = _held_loop(tmp_path, monkeypatch, [held] * 5, budgets=RepairBudgets())
    assert len(guidance) == 1 and calls == ["validate", "validate"]
    # Out of time, the cases stay held and the validation still passes.
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


@pytest.mark.parametrize(
    "setting,seconds",
    [(None, 1200.0), ("3600", 3600.0), ("0", 0.0), ("soon", 1200.0), ("-5", 1200.0), ("999999", 1200.0)],
    ids=["default-20-minutes", "longer", "off", "not-a-number", "negative", "beyond-the-ceiling"],
)
def test_the_held_case_budget_is_generous_and_set_by_its_environment_setting(monkeypatch, setting, seconds):
    if setting is None:
        monkeypatch.delenv("ALK_HELD_CASE_REPAIR_SECONDS", raising=False)
    else:
        monkeypatch.setenv("ALK_HELD_CASE_REPAIR_SECONDS", setting)
    assert RepairBudgets().held_case_seconds == seconds


def test_a_held_case_round_too_near_the_build_s_deadline_is_skipped_and_the_build_passes(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    monkeypatch.setattr(module, "_wall_clock", lambda: 1_000_000.0)
    asked = []
    # Less than the sealing margin is left: there is no time for a round and the validation after it.
    calls, guidance, controller = _held_loop(
        tmp_path,
        monkeypatch,
        [{"case": "negative_control_passed"}],
        asked=asked,
        deadline_at=1_000_000.0 + DEADLINE_MARGIN_SECONDS - 1,
    )
    assert asked == [] and guidance == [] and calls == ["validate"]
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


def test_a_held_case_round_is_cut_at_the_build_s_deadline_and_the_cases_stay_held(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    monkeypatch.setattr(module, "_wall_clock", lambda: 1_000_000.0)
    asked = []
    # A fraction of a second is left after the margin: the writer is stopped there, and what it began is undone.
    calls, guidance, controller = _held_loop(
        tmp_path,
        monkeypatch,
        [{"case": "negative_control_passed"}],
        asked=asked,
        deadline_at=1_000_000.0 + DEADLINE_MARGIN_SECONDS + 0.3,
        repair_sleep=20,
    )
    assert len(guidance) == 1 and calls == ["validate"]
    assert 0 < asked[0] <= 0.3
    assert not (tmp_path / "authoring" / "sub_goals.json").exists()
    assert controller.history.decisions[-1].action is RepairAction.CERTIFY


def test_a_build_s_deadline_is_its_own_when_given_else_its_start_plus_its_time_budget(monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness.authoring_entrypoint import build_deadline

    assert build_deadline(SimpleNamespace(deadline_at=5000.0), started=100.0) == 5000.0
    monkeypatch.setenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", "10800")
    assert build_deadline(SimpleNamespace(deadline_at=None), started=100.0) == 10900.0
    monkeypatch.delenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS")
    assert build_deadline(SimpleNamespace(), started=100.0) == 3400.0


def test_a_held_case_round_leaves_room_for_a_validation_as_long_as_the_last_one(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.prove_suite import DEADLINE_MARGIN_SECONDS

    monkeypatch.setattr(module, "_wall_clock", lambda: 1_000_000.0)
    # The validation took 100 s on the rounds' clock; every later reading is the same moment.
    readings = iter([0.0, 100.0])
    monkeypatch.setattr(module, "_held_clock", lambda: next(readings, 100.0))
    asked = []
    calls, guidance, _ = _held_loop(
        tmp_path,
        monkeypatch,
        [{"case": "negative_control_passed"}],
        asked=asked,
        deadline_at=1_000_000.0 + DEADLINE_MARGIN_SECONDS + 50,
    )
    # 50 s would fit a round, but not a round and another 100 s validation.
    assert asked == [] and guidance == [] and calls == ["validate"]


def _tally(runnable, cases, **held):
    return {"runnable": runnable, "cases": cases, "held": held}


def test_a_build_with_as_many_runnable_cases_as_it_asked_for_hands_nothing_back(tmp_path, monkeypatch):
    held = {"late": "negative_control_passed"}
    calls, guidance, _controller = _held_loop(
        tmp_path, monkeypatch, [(held, _tally(4, 5, negative_control_passed=1))], scenario_count=4
    )

    assert guidance == [] and calls == ["validate"]
    record = json.loads((tmp_path / "authoring" / "generic-harness" / "yield.json").read_text(encoding="utf-8"))
    assert record["line"] == "4 of 4 runnable; held: 1 because no check fails the wrong behaviour its control plays"


def test_a_build_short_of_what_it_asked_for_hands_its_held_cases_back_and_records_each_round(tmp_path, monkeypatch):
    held = {"late": "negative_control_passed", "lost": "not_solvable"}
    first = (
        held,
        {**_tally(3, 5, negative_control_passed=1, not_solvable=1),
         "held_cases": {"late": "negative_control_passed", "lost": "not_solvable"}},
    )
    second = ({}, _tally(5, 5))
    from fi.alk.harness import authoring_runtime_validation as module

    passed = []

    async def rewrite(held, authoring, *, repair, guidance, expected_count, seconds=300, replaceable=()):
        passed.append(set(replaceable))
        await repair("scenarios", module.held_case_guidance(held, replaceable))
        return True

    monkeypatch.setattr(module, "_rewrite_held_cases", rewrite)
    calls, guidance, _controller = _held_loop(tmp_path, monkeypatch, [first, second], scenario_count=5)

    assert calls == ["validate", "validate"] and len(guidance) == 1
    # Only the case held for how it is grounded may be replaced; the one whose checks pass a wrong behaviour is repaired.
    assert passed == [{"lost"}]
    assert "- lost: not_solvable [may be replaced]" in guidance[0][1]
    assert "- late: negative_control_passed\n" in guidance[0][1] + "\n"
    record = json.loads((tmp_path / "authoring" / "generic-harness" / "yield.json").read_text(encoding="utf-8"))
    assert (record["asked"], record["runnable"], record["held"]) == (5, 5, {})
    assert [(one["round"], one["held"], one["rewritten"]) for one in record["rounds"]] == [(1, 2, True)]
    assert record["line"] == "5 of 5 runnable"


def test_the_yield_line_names_each_hold_in_plain_words_most_common_first():
    from fi.alk.harness.authoring_runtime_validation import yield_line

    line = yield_line(200, _tally(170, 200, not_solvable=4, negative_control_passed=20, some_new_code=6))
    assert line == (
        "170 of 200 runnable; held: 20 because no check fails the wrong behaviour its control plays, "
        "6 because some new code, 4 because its reference solution does not pass on the world"
    )


def test_a_build_s_default_held_case_time_grows_with_the_cases_it_asked_for(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module

    monkeypatch.delenv("ALK_HELD_CASE_REPAIR_SECONDS", raising=False)
    budgets = []

    def read(root, budget=300):
        budgets.append(budget)
        return {}, _tally(0, 0)

    monkeypatch.setattr(module, "read_held", read)
    source, authoring = tmp_path / "source", tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("agent", encoding="utf-8")

    async def validate(*args):
        return 1

    async def repair(*args, **kwargs):
        return 0

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=200)
    asyncio.run(validate_and_repair(job, source, authoring, validate=validate, repair=repair))
    # 30 s for each of 200 cases, above the 20-minute floor.
    assert 5990 <= budgets[0] <= 6000


@pytest.mark.parametrize(
    "cases,setting,seconds",
    [(0, None, 1200.0), (10, None, 1200.0), (200, None, 6000.0), (1000, None, 14400.0), (200, "600", 600.0),
     (200, "0", 0.0)],
)
def test_the_held_case_budget_scales_with_the_cases_and_its_setting_wins(monkeypatch, cases, setting, seconds):
    from fi.alk.harness.repair_controller import held_case_repair_seconds

    if setting is None:
        monkeypatch.delenv("ALK_HELD_CASE_REPAIR_SECONDS", raising=False)
    else:
        monkeypatch.setenv("ALK_HELD_CASE_REPAIR_SECONDS", setting)
    assert held_case_repair_seconds(cases) == seconds


@pytest.mark.parametrize("setting,rounds", [(None, 3), ("5", 5), ("0", 0), ("11", 3), ("many", 3)])
def test_the_held_case_rounds_are_set_by_their_setting(monkeypatch, setting, rounds):
    if setting is None:
        monkeypatch.delenv("ALK_HELD_CASE_ROUNDS", raising=False)
    else:
        monkeypatch.setenv("ALK_HELD_CASE_ROUNDS", setting)
    assert RepairBudgets().held_case_rounds == rounds


def test_reading_held_cases_counts_runnable_and_held_from_the_proofs(tmp_path, monkeypatch):
    from fi.alk.harness import prove_suite as suite_module
    from fi.alk.harness.authoring_runtime_validation import read_held

    proofs = {
        "ok": {"proved": True, "blocked_reason": None},
        "kept": {"proved": False, "kept_as_written": True, "blocked_reason": "no_negative_control"},
        "late": {"proved": False, "blocked_reason": "negative_control_passed", "why": "it calls issue_refund"},
        "slow": {"proved": False, "blocked_reason": "validation_incomplete", "why": "ran out"},
    }
    monkeypatch.setattr(suite_module, "prove_suite", lambda *args, **kwargs: proofs)

    held, tally = read_held(tmp_path, budget=60)

    assert held == {"late": "it calls issue_refund"}
    assert tally == {
        "runnable": 2,
        "cases": 4,
        "held": {"negative_control_passed": 1, "validation_incomplete": 1},
        "held_cases": {"late": "negative_control_passed"},
    }


def test_a_held_case_replaced_by_a_case_in_its_own_cell_is_kept(tmp_path):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.scenario_tools import load_scenarios, write_scenarios

    root = _two_cases(tmp_path)
    cases = load_scenarios(root)
    cell = {"intent": "refund", "situation": "past the window"}
    write_scenarios([one.model_copy(update={"coverage": cell}) for one in cases], root)
    held_key = next(one.scenario_key for one in load_scenarios(root) if one.name == "held")

    async def repair(phase, text):
        kept = [one for one in load_scenarios(root) if one.name != "held"]
        new = next(one for one in load_scenarios(root) if one.name == "held").model_copy(
            update={"name": "held-by-email", "scenario_key": "held-by-email", "scenario_id": "held-by-email"}
        )
        import shutil

        # As the writer's drop does: the held case's folder goes.
        shutil.rmtree(root / "scenarios" / "held")
        write_scenarios([*kept, new], root)
        return 0

    snapshot = {p: p.read_bytes() for p in (root / "scenarios").rglob("*") if p.is_file()}
    # Held for a reason it must repair, it is never swapped: the replacement is undone.
    assert asyncio.run(module._rewrite_held_cases({held_key: "negative_control_passed"}, root, repair=repair,
                                                  guidance="", expected_count=2)) is False
    assert sorted(one.name for one in load_scenarios(root)) == ["held", "kept"]
    import shutil

    shutil.rmtree(root / "scenarios")
    for path, body in snapshot.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    assert asyncio.run(module._rewrite_held_cases({held_key: "not_solvable"}, root, repair=repair, guidance="",
                                                  expected_count=2, replaceable={held_key})) is True
    assert sorted(one.name for one in load_scenarios(root)) == ["held-by-email", "kept"]


def test_a_case_held_for_how_it_is_grounded_is_handed_back_to_be_replaced(tmp_path, monkeypatch):
    from fi.alk.harness import prove_suite as suite_module
    from fi.alk.harness.authoring_runtime_validation import read_held

    proofs = {
        "missing": {"proved": False, "blocked_reason": "not_ready", "why": "order O-999 is not in the world"},
        "no-tool": {"proved": False, "blocked_reason": "tool_not_on_agent", "why": "it calls refund_v2"},
    }
    monkeypatch.setattr(suite_module, "prove_suite", lambda *args, **kwargs: proofs)

    held, tally = read_held(tmp_path, budget=60)

    assert set(held) == {"missing", "no-tool"}
    assert tally["held_cases"] == {"missing": "not_ready", "no-tool": "tool_not_on_agent"}


def test_each_replacement_is_recorded_with_the_reason_it_was_allowed(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.scenario import Scenario

    on_disk = [["lost", "kept"], ["kept", "lost-by-email"]]
    monkeypatch.setattr(
        "fi.alk.harness.scenario_tools.load_scenarios",
        lambda root: [Scenario(name=key, scenario_key=key, instruction="i") for key in on_disk[0]],
    )

    async def rewrite(held, authoring, *, repair, guidance, expected_count, seconds=300, replaceable=()):
        on_disk.pop(0)
        return True

    monkeypatch.setattr(module, "_rewrite_held_cases", rewrite)
    first = ({"lost": "order 1046 cannot be refunded"},
             {**_tally(1, 2, not_solvable=1), "held_cases": {"lost": "not_solvable"}})
    _held_loop(tmp_path, monkeypatch, [first, ({}, _tally(2, 2))], scenario_count=2)

    record = json.loads((tmp_path / "authoring" / "generic-harness" / "yield.json").read_text(encoding="utf-8"))
    [round_] = record["rounds"]
    assert round_["replaced"] == [{"removed": "lost", "reason": "not_solvable"}]
    assert round_["added"] == ["lost-by-email"]


def test_missing_managed_engine_binary_fails_without_runtime_repair(tmp_path, monkeypatch):
    from fi.alk.harness import process_runtime as pr
    from fi.alk.harness.bundle_v2 import ManagedProcess
    from fi.alk.harness.diagnostics import RepairOwner

    source, authoring = tmp_path / "source", tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("pass\n")
    monkeypatch.setattr(pr.shutil, "which", lambda name: None if name == "redis-server" else "/usr/bin/" + name)
    manifest = SimpleNamespace(processes=[
        ManagedProcess(name="cache", kind="managed", user="svc-data", engine="redis", version="7"),
    ])
    provider = pr.ProcessRuntimeProvider(check_host_engine_binaries=True)
    repairs = []
    diagnostics = []

    async def validate(*args):
        try:
            await provider.provision(manifest, source=source, bundle_dir=authoring, work_directory=tmp_path)
        except pr.ProcessRuntimeError as exc:
            diagnostics.extend(exc.diagnostics)
            # validate_once preserves typed diagnostics across its redaction boundary.
            raise RuntimeValidationError("runtime", str(exc), diagnostics=exc.diagnostics) from None

    async def repair(*args, **kwargs):
        repairs.append(args)
        return 0

    with pytest.raises(RuntimeValidationError, match="redis-server"):
        asyncio.run(validate_and_repair(
            SimpleNamespace(metadata={"generic_harness_v1": True}), source, authoring,
            validate=validate, repair=repair,
        ))
    assert repairs == []
    diagnostic, = diagnostics
    assert diagnostic.code == "host_engine_binary_missing"
    assert diagnostic.owner is RepairOwner.INFRASTRUCTURE
    assert not diagnostic.retryable


def test_command_input_chat_ingress_repair_revalidates_and_passes(tmp_path, monkeypatch):
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.contract import CommandInput, CommandInputMode, RuntimeInterface

    source = tmp_path / "source"
    (source / "src" / "m2a").mkdir(parents=True)
    (source / "src" / "m2a" / "__init__.py").write_text("", encoding="utf-8")
    (source / "src" / "m2a" / "cli.py").write_text(
        "import argparse\ndef main():\n    parser = argparse.ArgumentParser()\n    parser.add_argument('file')\n",
        encoding="utf-8",
    )
    (source / "pyproject.toml").write_text(
        "[build-system]\nrequires=['hatchling']\nbuild-backend='hatchling.build'\n"
        "[project]\nname='m2a'\nversion='0.1.0'\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="m2a",
        modality="chat",
        conversational=False,
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "-m", "m2a.cli"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    path = authoring / "contract.json"
    path.write_text(contract.model_dump_json(), encoding="utf-8")
    seen_commands = []
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="submitted command exited 2: missing transcript argument",
    )

    async def validate(*args):
        current = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
        seen_commands.append(
            (
                list(current.runtime.command),
                current.runtime.interface.command_input.mode
                if current.runtime.interface.command_input
                else None,
            )
        )
        if current.runtime.interface.command_input is None:
            raise RuntimeValidationError(
                "environment", "CLI exited 2", diagnostics=(diagnostic,)
            )
        return 0

    async def inspect(root, current, diagnostics, *, allow_ingress_repair=False, **kwargs):
        assert allow_ingress_repair is True
        return RuntimePlanPatch(
            mode=runtime_repair.RuntimeRepairMode.CHAT_INGRESS,
            base_contract_hash=_contract_hash(current),
            runtime=current.runtime.model_copy(
                update={
                    "command": ["python", "-m", "m2a.cli", "run", "{{input_file}}"],
                    "interface": RuntimeInterface(
                        kind="command",
                        protocol="fi.alk",
                        command_input=CommandInput(
                            mode=CommandInputMode.TEMP_FILE, filename="transcript.txt"
                        ),
                    ),
                }
            ),
            evidence_paths=("pyproject.toml", "src/m2a/cli.py"),
            diagnostic_codes=("chat_ingress_failed",),
            summary="Pass per-turn transcript via temp_file.",
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
    asyncio.run(
        validate_and_repair(
            SimpleNamespace(metadata={"generic_harness_v1": True}),
            source,
            authoring,
            validate=validate,
            readiness_only=True,
        )
    )

    assert seen_commands == [
        (["python", "-m", "m2a.cli"], None),
        (["python", "-m", "m2a.cli", "run", "{{input_file}}"], CommandInputMode.TEMP_FILE),
    ]
    repaired = AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
    assert repaired.runtime.interface.command_input == CommandInput(
        mode=CommandInputMode.TEMP_FILE, filename="transcript.txt"
    )


def test_validate_once_refuses_interactive_repl_before_provisioning(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness import failure_record
    from fi.alk.harness.contract import RuntimeInterface
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.job import FailureCause

    source = tmp_path / "source"
    source.mkdir()
    (source / "repl.py").write_text(
        "def main():\n    while True:\n        print(input('You: '))\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="repl-agent",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "repl.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    (authoring / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    failure_path = tmp_path / "work-failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", failure_path)
    repair_calls = []

    async def forbidden_repair(*args, **kwargs):
        repair_calls.append(args)
        raise AssertionError("interactive REPL should reject immediately without repair")

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=lambda current_job, current_source, current_authoring: module.validate_once(
                    current_job,
                    current_source,
                    current_authoring,
                    local_runtime=True,
                    readiness_only=True,
                ),
                repair=forbidden_repair,
                readiness_only=True,
            )
        )

    error = exc_info.value
    assert error.cause is FailureCause.CHAT_INGRESS_UNSUPPORTED
    assert len(error.diagnostics) == 1
    assert error.diagnostics[0].code == "unsupported_chat_ingress"
    assert error.diagnostics[0].owner is RepairOwner.UNSUPPORTED
    assert error.diagnostics[0].retryable is False
    assert repair_calls == []
    assert not (authoring / "failure.json").exists()
    recorded = json.loads(failure_path.read_text(encoding="utf-8"))
    assert recorded["domain"] == "agent"
    assert "unsupported_chat_ingress" in recorded["message"]


def test_validate_and_repair_propagates_repair_unsupported_chat_ingress_refusal(
    tmp_path, monkeypatch
):
    from fi.alk.harness import failure_record, runtime_repair
    from fi.alk.harness.contract import RuntimeInterface
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.job import FailureCause

    source = tmp_path / "source"
    source.mkdir()
    (source / "cli.py").write_text(
        "def main():\n    while True:\n        print(input('> '))\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="repl-with-flags",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "cli.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    (authoring / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    failure_path = tmp_path / "work-failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", failure_path)
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="EOFError reading interactive prompt",
    )

    async def validate(*args):
        raise RuntimeValidationError(
            "environment", "EOFError reading interactive prompt", diagnostics=(diagnostic,)
        )

    async def inspect(root, current, diagnostics, *, allow_ingress_repair=False, **kwargs):
        assert allow_ingress_repair is True
        return runtime_repair.UnsupportedChatIngressRefusal(
            evidence_paths=("cli.py",),
            reason="Only an interactive input() REPL exists in cli.py.",
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                readiness_only=True,
            )
        )

    error = exc_info.value
    assert error.cause is FailureCause.CHAT_INGRESS_UNSUPPORTED
    assert error.diagnostics[0].code == "unsupported_chat_ingress"
    assert error.diagnostics[0].owner is RepairOwner.UNSUPPORTED
    assert error.diagnostics[0].retryable is False
    assert not (authoring / "failure.json").exists()
    recorded = json.loads(failure_path.read_text(encoding="utf-8"))
    assert recorded["domain"] == "agent"
    assert "unsupported_chat_ingress" in recorded["message"]


def test_validate_and_repair_rejects_unsupported_chat_ingress_refusal_outside_readiness(
    tmp_path, monkeypatch
):
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.contract import RuntimeInterface

    source = tmp_path / "source"
    source.mkdir()
    (source / "cli.py").write_text(
        "def main():\n    while True:\n        print(input('> '))\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="repl-with-flags",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "cli.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    (authoring / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="EOFError",
    )

    async def validate(*args):
        raise RuntimeValidationError("environment", "EOFError", diagnostics=(diagnostic,))

    async def inspect(root, current, diagnostics, *, allow_ingress_repair=False, **kwargs):
        assert allow_ingress_repair is False
        return runtime_repair.UnsupportedChatIngressRefusal(
            evidence_paths=("cli.py",), reason="Interactive REPL."
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
    with pytest.raises(ValueError, match="runtime_repair_ingress_refusal_not_allowed"):
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                readiness_only=False,
            )
        )


def test_validate_once_does_not_refuse_eof_safe_loop_and_repairs_to_stdin_text(
    tmp_path, monkeypatch
):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.contract import CommandInput, CommandInputMode, RuntimeInterface

    source = tmp_path / "source"
    source.mkdir()
    (source / "repl_eof.py").write_text(
        "def reply(user):\n"
        "    return f'reply: {user}'\n"
        "while True:\n"
        "    try:\n"
        "        user = input('You: ')\n"
        "    except (EOFError, KeyboardInterrupt):\n"
        "        break\n"
        "    print(reply(user))\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="eof-safe-repl",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "repl_eof.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    contract_path = authoring / "contract.json"
    contract_path.write_text(contract.model_dump_json(), encoding="utf-8")

    # Confirm validate_once does not preempt before provisioning; it reaches credential prep.
    sentinel = RuntimeError("reached_provisioning_stage")
    monkeypatch.setattr(
        module, "_prepare_runtime_work", lambda *args, **kwargs: (_ for _ in ()).throw(sentinel)
    )
    with pytest.raises(RuntimeError, match="reached_provisioning_stage"):
        asyncio.run(
            module.validate_once(
                SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1),
                source,
                authoring,
                local_runtime=True,
                readiness_only=True,
            )
        )

    # Confirm chat_ingress repair can switch the EOF-safe loop to stdin_text and pass.
    seen_modes = []
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="CLI failed under JSON stdin",
    )

    async def validate(*args):
        current = AgentContract.model_validate_json(
            contract_path.read_text(encoding="utf-8")
        )
        mode = (
            current.runtime.interface.command_input.mode
            if current.runtime.interface.command_input
            else None
        )
        seen_modes.append(mode)
        if mode is not CommandInputMode.STDIN_TEXT:
            raise RuntimeValidationError(
                "environment", "CLI failed under JSON stdin", diagnostics=(diagnostic,)
            )
        return 0

    async def inspect(root, current, diagnostics, *, allow_ingress_repair=False, **kwargs):
        assert allow_ingress_repair is True
        return RuntimePlanPatch(
            mode=runtime_repair.RuntimeRepairMode.CHAT_INGRESS,
            base_contract_hash=_contract_hash(current),
            runtime=current.runtime.model_copy(
                update={
                    "interface": RuntimeInterface(
                        kind="command",
                        protocol="fi.alk",
                        command_input=CommandInput(mode=CommandInputMode.STDIN_TEXT),
                    )
                }
            ),
            evidence_paths=("repl_eof.py",),
            diagnostic_codes=("chat_ingress_failed",),
            summary="Switch EOFError-safe REPL loop to stdin_text.",
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
    asyncio.run(
        validate_and_repair(
            SimpleNamespace(metadata={"generic_harness_v1": True}),
            source,
            authoring,
            validate=validate,
            readiness_only=True,
        )
    )

    assert seen_modes == [None, CommandInputMode.STDIN_TEXT]
    repaired = AgentContract.model_validate_json(contract_path.read_text(encoding="utf-8"))
    assert repaired.runtime.interface.command_input == CommandInput(
        mode=CommandInputMode.STDIN_TEXT
    )


def test_validate_once_does_not_refuse_configured_stdin_text_early(tmp_path, monkeypatch):
    from fi.alk.harness import authoring_runtime_validation as module
    from fi.alk.harness.contract import CommandInput, CommandInputMode, RuntimeInterface

    source = tmp_path / "source"
    source.mkdir()
    (source / "repl.py").write_text(
        "while True:\n    user = input('You: ')\n    print(user)\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="stdin-text-configured",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "repl.py"],
            interface=RuntimeInterface(
                kind="command",
                protocol="fi.alk",
                command_input=CommandInput(mode=CommandInputMode.STDIN_TEXT),
            ),
        ),
    )
    (authoring / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")

    sentinel = RuntimeError("reached_provisioning_stage")
    monkeypatch.setattr(
        module, "_prepare_runtime_work", lambda *args, **kwargs: (_ for _ in ()).throw(sentinel)
    )
    with pytest.raises(RuntimeError, match="reached_provisioning_stage"):
        asyncio.run(
            module.validate_once(
                SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1),
                source,
                authoring,
                local_runtime=True,
                readiness_only=True,
            )
        )


def test_validate_and_repair_rejects_refusal_for_flask_app(tmp_path, monkeypatch):
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.contract import RuntimeInterface

    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n", encoding="utf-8"
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(
        agent="flask-agent",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "app.py"],
            interface=RuntimeInterface(kind="command", protocol="fi.alk"),
        ),
    )
    (authoring / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="connection failed",
    )

    async def validate(*args):
        raise RuntimeValidationError(
            "environment", "connection failed", diagnostics=(diagnostic,)
        )

    async def inspect(root, current, diagnostics, *, allow_ingress_repair=False, **kwargs):
        return runtime_repair.UnsupportedChatIngressRefusal(
            evidence_paths=("app.py",), reason="False refusal on a Flask app."
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", inspect)
    with pytest.raises(ValueError, match="runtime_repair_repl_evidence_required"):
        asyncio.run(
            validate_and_repair(
                SimpleNamespace(metadata={"generic_harness_v1": True}),
                source,
                authoring,
                validate=validate,
                readiness_only=True,
            )
        )


def test_short_non_secret_build_inputs_are_not_redacted_while_long_inputs_and_short_secrets_are(
    tmp_path, monkeypatch
):
    from fi.alk.harness import (
        bundle_author_v2,
        input_requests,
        process_preflight,
        process_runtime,
    )

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    # Real secret of length 1 must remain redacted even though non-secret build inputs < 8 are not.
    secrets.write_text('{"TINY_SECRET":"Q"}', encoding="utf-8")
    logs = authoring / "generic-harness" / "process-logs"
    logs.mkdir(parents=True)

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, **kwargs):
            raise process_runtime.ProcessRuntimeError(
                "depends_on", "depends_on_timeout", "readiness probe timed out"
            )

        async def close(self, **kwargs):
            (logs / ("worlds-w0-agent-" + "b" * 32 + ".log")).write_text(
                "11:30:46.253 INFO custom-build-tag-99 marker=Q\n",
                encoding="utf-8",
            )

    def compile_bundle(**kwargs):
        return SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
                control_service="agent",
            )
        )

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *a, **k: None)

    job = SimpleNamespace(
        agent=SimpleNamespace(secret_refs={}),
        metadata={
            "input_requests": {"version": 1},
            "build_inputs": {
                "q1": {
                    "type": "supply_missing_env_var",
                    "subject": "MAX_RETRIES",
                    "value": "3",
                },
                "q2": {
                    "type": "supply_missing_env_var",
                    "subject": "CUSTOM_ENDPOINT_TAG",
                    "value": "custom-build-tag-99",
                },
            },
        },
    )
    with pytest.raises(RuntimeValidationError) as caught:
        asyncio.run(
            validate_once(
                job,
                tmp_path,
                authoring,
                secrets_path=secrets,
                local_runtime=True,
            )
        )

    # sync_non_secret_build_inputs still persisted both short and long build inputs to disk.
    persisted = input_requests.load_build_input_env(authoring)
    assert persisted["MAX_RETRIES"] == "3"
    assert persisted["CUSTOM_ENDPOINT_TAG"] == "custom-build-tag-99"

    for evidence in (caught.value.process_evidence, caught.value.target_process_evidence):
        # Short non-secret build input "3" did NOT mangle the timestamp.
        assert "11:30:46.253" in evidence
        # 8+ char non-secret build input IS redacted.
        assert "custom-build-tag-99" not in evidence
        # 1-char real secret "Q" IS STILL redacted.
        assert "marker=<redacted>" in evidence
        assert "marker=Q" not in evidence


def _validate_invariants_with_stubs(
    tmp_path,
    monkeypatch,
    *,
    run_evidence: dict,
    strict: bool = False,
    held_keys: tuple[str, ...] = ("0",),
    chat_events: list | None = None,
):
    from fi.alk.harness import (
        action_certification,
        authoring_runtime_validation,
        bundle_author_v2,
        certification,
        contract,
        hosted_entrypoint,
        outbound,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
        tool_certification,
    )
    from fi.alk.harness.bundle_v2 import BundleProvenanceV2, EnvironmentBundleV2

    original = tmp_path / "execution-secrets.json"
    original.write_text("{}")
    authoring = tmp_path / "authoring"
    (authoring / "generic-harness").mkdir(parents=True)
    (authoring / "contract.json").write_text("{}")

    class World:
        def __init__(self) -> None:
            self.state = "baseline"

        def read_only(self):
            return self

    world = World()

    def setup(target):
        if chat_events is not None:
            target.state = "dirty-setup"

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, work_directory, **kwargs):
            (work_directory / "artifacts").mkdir()
            (work_directory / "artifacts" / "build.json").write_text("{}")
            endpoints = (
                {"target_http": SimpleNamespace(address="http://unused.invalid")}
                if chat_events is not None
                else {}
            )
            return [SimpleNamespace(endpoints=endpoints, world_index=0)]

        async def clone_world_database(self, runtime, name):
            return runtime if chat_events is None else None

        async def reset(self, *args, **kwargs):
            if chat_events is not None:
                chat_events.append(("reset", world.state))
            world.state = "baseline"

        async def close(self, **kwargs):
            pass

    class Factory:
        def __init__(self, work, bundle=None):
            pass

        async def create(self, *args, **kwargs):
            return world

    class Store:
        RUNTIME_EVIDENCE = CERTIFICATION = "unused"

        def __init__(self, root):
            pass

        def read_source_model(self):
            return SimpleNamespace(actions=[])

        def write_action_certification(self, report):
            pass

    runtime_obj = None
    if chat_events is not None:
        from fi.alk.harness import chat_call_runner, chat_readiness

        runtime_obj = SimpleNamespace(
            source_subfolder="",
            interface=SimpleNamespace(kind="http", include_tools=False),
        )

        async def chat(_request):
            chat_events.append(("chat", world.state))
            world.state = "dirty-chat"
            return SimpleNamespace(
                metadata={"external_agent": {"success": True}},
                content="hello",
                tool_calls=[],
            )

        monkeypatch.setattr(
            chat_readiness,
            "create_chat_wrapper",
            lambda *a, **kw: SimpleNamespace(call=chat),
        )
        monkeypatch.setattr(
            chat_call_runner,
            "_scenario_document",
            lambda bundle, key: {"scenario_key": key},
        )

    async def no_invariants(*args, **kwargs):
        return []

    original_check = source_data_invariants.check_invariants

    async def case_checks(_world, _checks, *, scenario_key=None):
        if scenario_key in held_keys:
            await original_check(
                SimpleNamespace(query=lambda _sql: [{"record": "private detail"}]),
                [
                    {
                        "name": "no_overlap",
                        "violations_sql": "SELECT record",
                        "evidence": [],
                    }
                ],
            )

    def author_bundle(**kwargs):
        kwargs["output"].mkdir()
        (kwargs["output"] / "contract.json").write_text("{}")
        return EnvironmentBundleV2.model_construct(
            schema_version="futureagi.environment-bundle.v2",
            digest="sha256:" + "0" * 64,
            name="test",
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            ),
            processes=[],
            seed=None,
            capabilities={},
            readiness=[],
            files=[],
            provenance=BundleProvenanceV2.model_construct(
                source_digest="sha256:" + "0" * 64,
                source_kind="local_repository",
            ),
            metadata={},
        )

    class _StubAgentContract:
        @classmethod
        def model_validate_json(cls, text):
            return SimpleNamespace(
                modality="voice" if chat_events is None else "text",
                runtime=runtime_obj,
                tool_names=list,
                tools=[],
                tool_entrypoints=[],
                dependencies=[],
                environment_needs=(),
            )

    scenarios = [
        SimpleNamespace(
            scenario_key=str(i),
            scenario_id=str(i),
            setup=setup,
            ready=lambda w: True,
        )
        for i in range(10)
    ]

    for module, name, value in (
        (authoring_runtime_validation, "_database_lanes", lambda: 3),
        (authoring_runtime_validation, "_world_isolation_status", lambda output: None),
        (
            authoring_runtime_validation,
            "world_state_digest",
            lambda w, *, source_only=False: w.state,
        ),
        (authoring_runtime_validation, "_GeneratedWorldActionAdapter", lambda w: None),
        (
            authoring_runtime_validation,
            "_setup_check_keys",
            lambda *args: [str(i) for i in range(len(scenarios))],
        ),
        (
            authoring_runtime_validation,
            "_write_runtime_evidence",
            lambda **kwargs: run_evidence.update(kwargs),
        ),
        (authoring_runtime_validation, "_freeze_certified_bundle", lambda *args: None),
        (process_runtime, "ProcessRuntimeProvider", Provider),
        (hosted_entrypoint, "ProcessWorldFactory", Factory),
        (certification, "GenericHarnessArtifactStore", Store),
        (contract, "AgentContract", _StubAgentContract),
        (
            tool_certification,
            "certify_tool_inventory",
            lambda *args, **kwargs: SimpleNamespace(
                tools=[], external_driver_blockers=[]
            ),
        ),
        (
            action_certification,
            "certify_actions",
            lambda *args, **kwargs: SimpleNamespace(actions=[]),
        ),
        (bundle_author_v2, "author_bundle_v2", author_bundle),
        (process_preflight, "preflight_bundle", lambda *args, **kwargs: None),
        (
            outbound,
            "load_capabilities",
            lambda *, unlink: SimpleNamespace(attempt_id="test", expires_at=None),
        ),
        (source_data_invariants, "author_invariants", no_invariants),
        (source_data_invariants, "check_invariants", case_checks),
        (scenario_source, "load_scenarios", lambda bundle, *, defer_execution=False: scenarios),
    ):
        monkeypatch.setattr(module, name, value)

    job = SimpleNamespace(
        job_id="job-invariants",
        agent=SimpleNamespace(secret_refs={}),
        run_id="run-invariants",
        scenario_count=10,
        seed=0,
        runtime=SimpleNamespace(cpu_units=4, memory_mb=8192),
        metadata={"generic_harness_v1": True, "certify_only": strict},
    )
    assert (
        asyncio.run(
            validate_once(
                job,
                tmp_path,
                authoring,
                secrets_path=original,
                reuse_invariants_only=True,
            )
        )
        == 10
    )


def test_run_seal_holds_only_the_case_that_breaks_a_source_invariant(
    tmp_path, monkeypatch
):
    evidence: dict = {}
    _validate_invariants_with_stubs(tmp_path, monkeypatch, run_evidence=evidence)
    assert evidence["count"] == 9
    assert evidence["manifest"].metadata["scenario_invariant_failures"] == {
        "0": ["no_overlap"]
    }
    passed = tmp_path / "authoring" / "generic-harness" / "setup-checks-passed.json"
    assert json.loads(passed.read_text()) == list("123456789")


def test_all_held_run_seal_resets_dirty_setup_before_chat(tmp_path, monkeypatch):
    events: list = []
    evidence: dict = {}
    _validate_invariants_with_stubs(
        tmp_path,
        monkeypatch,
        run_evidence=evidence,
        held_keys=tuple(map(str, range(10))),
        chat_events=events,
    )
    assert evidence["count"] == 0
    index = events.index(("chat", "baseline"))
    assert events[index - 1 : index + 2] == [
        ("reset", "dirty-setup"),
        ("chat", "baseline"),
        ("reset", "dirty-chat"),
    ]
    receipt = json.loads(
        (tmp_path / "authoring/generic-harness/runtime-readiness.json").read_text()
    )
    assert (receipt["status"], receipt["reset"]) == ("passed", "equivalent")


def test_mixed_run_seal_chat_receipt_names_final_manifest(tmp_path, monkeypatch):
    from fi.alk.harness.bundle_v2 import seal_bundle_v2

    evidence: dict = {}
    _validate_invariants_with_stubs(
        tmp_path, monkeypatch, run_evidence=evidence, chat_events=[]
    )
    manifest = evidence["manifest"]
    assert manifest.metadata["scenario_invariant_failures"] == {"0": ["no_overlap"]}
    (path,) = (tmp_path / "authoring/generic-harness/chat-readiness").glob("*.json")
    receipt = json.loads(path.read_text())
    assert receipt["status"] == "passed"
    assert receipt["scenario_key"] in set("123456789")
    assert receipt["bundle_digest"] == manifest.digest == seal_bundle_v2(manifest)


def test_strict_pair_validation_still_rejects_the_same_case(tmp_path, monkeypatch):
    with pytest.raises(RuntimeValidationError, match="no_overlap"):
        _validate_invariants_with_stubs(
            tmp_path, monkeypatch, run_evidence={}, strict=True
        )


@pytest.mark.parametrize(
    ("case_name", "agent_source"),
    [
        (
            "direct_print",
            "print('Store loaded')\n\ndef run_agent(message: str) -> str:\n    return message\n",
        ),
        (
            "setup_tracing",
            "def setup_tracing():\n    print('tracing ready')\n\n"
            "setup_tracing()\n\n"
            "def run_agent(message: str) -> str:\n    return message\n",
        ),
        (
            "otel_instrumentor",
            "from openinference import OpenAIInstrumentor\n"
            "OpenAIInstrumentor().instrument(tracer_provider=object())\n\n"
            "def run_agent(message: str) -> str:\n    return message\n",
        ),
    ],
)
def test_probe_runtime_readiness_rejects_callable_only_python_command_before_false_pass(
    tmp_path: Path, case_name: str, agent_source: str
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.authoring_runtime_validation import _probe_runtime_readiness
    from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface

    source = tmp_path / f"src_{case_name}"
    source.mkdir()
    (source / "agent.py").write_text(agent_source, encoding="utf-8")
    authoring = tmp_path / f"auth_{case_name}"
    authoring.mkdir()

    contract = AgentContract(
        name="demo",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "agent.py"],
            interface=RuntimeInterface(
                kind="command",
                protocol="fi.alk",
                command_input={"mode": "stdin_text"},
            ),
        ),
    )

    factory_called = False

    class _ExplodingFactory:
        async def create(self, *_a, **_k):
            nonlocal factory_called
            factory_called = True
            raise AssertionError("factory.create must not be called before CLI check fails")

    runtime = SimpleNamespace(
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:9999")}
    )
    job = SimpleNamespace(seed=0)
    manifest = SimpleNamespace(digest="sha256:" + "0" * 64)

    with pytest.raises(RuntimeValidationError, match="command-entrypoint-not-cli") as exc_info:
        asyncio.run(
            _probe_runtime_readiness(
                job=job,
                source=source,
                authoring=authoring,
                manifest=manifest,
                contract=contract,
                provider=SimpleNamespace(),
                runtime=runtime,
                factory=_ExplodingFactory(),
                work=tmp_path,
                values={},
                redactions=[],
            )
        )
    assert factory_called is False
    assert exc_info.value.diagnostics
    assert exc_info.value.diagnostics[0].code == "chat_ingress_failed"


def test_validate_once_preserves_target_default_model_while_redacting_keys_simulator_and_build_inputs(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness import (
        authoring_runtime_validation,
        bundle_author_v2,
        hosted_entrypoint,
        input_requests,
        process_preflight,
        process_runtime,
    )
    from fi.alk.harness.bundle_v2 import BundleRuntimeV2, EvidenceSeam, RuntimeKindV2

    # Reproduce l5-dspy: DEFAULT_MODEL + ANTHROPIC_API_KEY under target_provider,
    # ALK_HARNESS_MODEL under simulator_provider, plus a long build_input value.
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    secrets_file = tmp_path / "secrets.json"
    raw_secrets = {
        "ANTHROPIC_API_KEY": "sk-ant-secret-key-9876543210",
        "DEFAULT_MODEL": "claude-3-opus-20240229",
        "ALK_HARNESS_MODEL": "gemini-sim-secret-2026",
    }
    secrets_file.write_text(json.dumps(raw_secrets), encoding="utf-8")

    build_input_secret = "custom-long-build-input-token-012345"
    monkeypatch.setattr(
        input_requests,
        "sync_non_secret_build_inputs",
        lambda _job, _authoring: {"CUSTOM_TENANT_URL": build_input_secret},
    )
    purposes = {
        "ANTHROPIC_API_KEY": "target_provider",
        "DEFAULT_MODEL": "target_provider",
        "ALK_HARNESS_MODEL": "simulator_provider",
    }
    monkeypatch.setattr(
        hosted_entrypoint,
        "job_secret_purposes",
        lambda _job: purposes,
    )

    class _BoomProvider:
        async def provision(self, *args, **kwargs):
            log_dir = authoring / "generic-harness" / "process-logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "worlds-w0-agent-test.log").write_text(
                "Configured DSPy with model: anthropic/claude-3-opus-20240229\n"
                f"key=sk-ant-secret-key-9876543210 sim=gemini-sim-secret-2026 bi={build_input_secret}\n",
                encoding="utf-8",
            )
            raise process_runtime.ProcessRuntimeError(
                "start",
                "readiness_timeout",
                "Configured DSPy with model: anthropic/claude-3-opus-20240229 "
                f"(key=sk-ant-secret-key-9876543210 sim=gemini-sim-secret-2026 bi={build_input_secret})",
                process="agent",
            )

        async def close(self, **kwargs) -> None:
            pass

    monkeypatch.setattr(
        authoring_runtime_validation,
        "_runtime_provider",
        lambda *a, **k: _BoomProvider(),
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "_prepare_runtime_work",
        lambda _job, _work, sp, **_k: sp,
    )

    def _author_bundle(**kwargs):
        kwargs["output"].mkdir(parents=True, exist_ok=True)
        (kwargs["output"] / "contract.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(
            digest="sha256:t",
            processes=(),
            metadata={},
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.HTTP_TOOL,
            ),
        )

    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", _author_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *a, **k: None)

    job = SimpleNamespace(
        agent=SimpleNamespace(secret_refs={}),
        scenario_count=1,
        seed=0,
        runtime=SimpleNamespace(cpu_units=4, memory_mb=8192),
        metadata={"generic_harness_v1": True},
    )
    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_once(
                job,
                source,
                authoring,
                secrets_path=secrets_file,
            )
        )

    # 1. validate_once preserves DEFAULT_MODEL while redacting API key, simulator model, and long build_inputs.
    err_text = str(exc_info.value)
    assert "anthropic/claude-3-opus-20240229" in err_text
    assert "sk-ant-secret-key-9876543210" not in err_text
    assert "gemini-sim-secret-2026" not in err_text
    assert build_input_secret not in err_text
    evidence_blobs = "\n".join(
        part
        for part in (
            exc_info.value.process_evidence,
            exc_info.value.target_process_evidence,
        )
        if part
    )
    assert evidence_blobs
    assert "anthropic/claude-3-opus-20240229" in evidence_blobs
    assert "sk-ant-secret-key-9876543210" not in evidence_blobs
    assert "gemini-sim-secret-2026" not in evidence_blobs
    assert build_input_secret not in evidence_blobs

    # 2. _build_step_evidence preserves DEFAULT_MODEL while redacting API key and simulator model.
    evidence_text = process_runtime._build_step_evidence(
        stdout=(
            "Configured DSPy with model: anthropic/claude-3-opus-20240229\n"
            "key=sk-ant-secret-key-9876543210 sim=gemini-sim-secret-2026\n"
        ),
        stderr='[anthropic/claude-3-opus-20240229] model "claude-3-opus-20240229" not found',
        step=["uv", "run", "agent.py"],
        process="agent",
        attempt=0,
        directory=tmp_path,
        secret_values=raw_secrets,
        retain_log=None,
        secret_purposes=purposes,
    )
    assert "anthropic/claude-3-opus-20240229" in evidence_text
    assert 'model "claude-3-opus-20240229" not found' in evidence_text
    assert "sk-ant-secret-key-9876543210" not in evidence_text
    assert "gemini-sim-secret-2026" not in evidence_text

    # 3. _retain_process_log filters self._secret_values using self._secret_purposes.
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent_log = work_dir / "agent.log"
    agent_log.write_text(
        "Configured DSPy with model: anthropic/claude-3-opus-20240229\n"
        "key=sk-ant-secret-key-9876543210 sim=gemini-sim-secret-2026\n",
        encoding="utf-8",
    )
    retain_dir = tmp_path / "retained-logs"
    provider = process_runtime.ProcessRuntimeProvider(generic_artifact_root=retain_dir)
    provider._diagnostic_work_directory = work_dir
    provider._secrets_loaded = True
    provider._secret_values = dict(raw_secrets)
    provider._secret_purposes = dict(purposes)
    provider._retain_process_log(agent_log)
    retained_logs = list(retain_dir.rglob("*.log"))
    assert len(retained_logs) == 1
    retained_text = retained_logs[0].read_text(encoding="utf-8")
    assert "anthropic/claude-3-opus-20240229" in retained_text
    assert "sk-ant-secret-key-9876543210" not in retained_text
    assert "gemini-sim-secret-2026" not in retained_text
def test_check_setups_preserves_bounded_simulator_failure_and_diagnostics_across_scenarios(
    tmp_path, monkeypatch
):
    """Bug #18: multi-scenario ready_broken failures must preserve HarnessFailure(SIMULATOR, ready_broken),
    bounded message (<=2000), merged scenario_keys, and ready_condition_invalid diagnostics."""
    from unittest.mock import AsyncMock

    from fi.alk.harness import (
        authoring_runtime_validation as module,
        bundle_author_v2,
        hosted_entrypoint,
        hosted_scheduler,
        process_preflight,
        source_data_invariants,
    )
    from fi.alk.harness.hosted_scheduler import ReceiptFailure
    from fi.alk.harness.job import FailureDomain, HarnessStage

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    original = tmp_path / "execution-secrets.json"
    original.write_text("{}")
    runtime = SimpleNamespace(endpoints={}, world_index=0)
    provider = SimpleNamespace(
        provision=AsyncMock(return_value=[runtime]),
        reset=AsyncMock(),
        close=AsyncMock(),
    )
    world = SimpleNamespace()
    world.read_only = lambda: world
    factory = SimpleNamespace(create=AsyncMock(return_value=world))

    def compile_bundle(*, output, **kwargs):
        for key in ("case_alpha", "case_beta"):
            folder = output / "scenarios" / key
            (folder / "checks").mkdir(parents=True)
            (folder / "scenario.json").write_text(
                json.dumps({"scenario_key": key, "sub_goals": ["works"], "instruction": "test"})
            )
            (folder / "setup.py").write_text("def setup(world):\n    return None\n")
            (folder / "ready.py").write_text("def ready(world):\n    return None\n")
            (folder / "checks" / "works.py").write_text("def check(world, calls):\n    return True\n")
        (output / "contract.json").write_text('{"modality":"chat","tools":[]}')
        return SimpleNamespace(
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS, evidence_seam=EvidenceSeam.HTTP_TOOL
            )
        )

    long_detail = "RuntimeError: ready worker raised AttributeError " + ("x" * 1500)

    async def phase(fn, target, *, phase, **kwargs):
        if phase == "ready":
            return SimpleNamespace(
                value=None,
                failure=ReceiptFailure(
                    domain="simulator",
                    stage="running",
                    code="ready_broken",
                    message=long_detail,
                ),
            )
        return SimpleNamespace(value=True, failure=None)

    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "_runtime_provider", lambda *args, **kwargs: provider)
    monkeypatch.setattr(module, "play_this_attempt", AsyncMock())
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", lambda *args: factory)
    monkeypatch.setattr(hosted_scheduler, "_run_phase", phase)
    monkeypatch.setattr(source_data_invariants, "check_invariants", AsyncMock())

    job = SimpleNamespace(
        job_id="validation-ready-broken",
        agent=SimpleNamespace(secret_refs={}),
        scenario_count=2,
        seed=0,
        runtime=SimpleNamespace(cpu_units=1, memory_mb=4096),
        metadata={},
    )
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_once(
                job,
                tmp_path,
                authoring,
                secrets_path=original,
                local_runtime=True,
                skip_invariants=True,
            )
        )

    err = exc_info.value
    assert err.phase == "scenarios"
    assert err.failure is not None
    assert err.failure.code == "ready_broken"
    assert err.failure.domain is FailureDomain.SIMULATOR
    assert err.failure.stage is HarnessStage.VALIDATING_SCENARIOS
    assert len(err.failure.message) <= 2000
    assert err.failure.details.get("scenario_keys") == ["case_alpha", "case_beta"]
    assert any(d.code == "ready_condition_invalid" for d in err.diagnostics)


class _HostedTables:
    """A world that holds only database tables, with the hosted world's errors."""

    def __init__(self, tables):
        self._tables = tables

    def _visible_tables(self):
        return sorted(self._tables)

    def read_only(self):
        return self

    def state(self):
        if not self._tables:
            raise WorldUnavailable("this world's public schema holds no tables to observe")
        return {name: list(rows) for name, rows in self._tables.items()}

    def put(self, collection, record, *, key=""):
        if collection not in self._tables:
            raise WorldUsageError(f"{collection!r} is not a table in this world")
        self._tables[collection].append(record)


READY_CUSTOMERS = (
    "def ready(world):\n"
    "    customers = world.state().get('customers', {})\n"
    "    return None if 'C-1' in customers else 'C-1 is missing'\n"
)
READY_TICKETS = (
    "def ready(world):\n"
    "    return None if world.state()['tickets'] else 'no open ticket'\n"
)
CUSTOMERS = {"customers": {"C-1": {"name": "Ada"}}}


@pytest.fixture
def validate_scenarios(tmp_path, monkeypatch):
    """Run `validate_and_repair` over real scenario code; return its error, or None, and the repair requests."""
    from unittest.mock import AsyncMock

    from fi.alk.harness import (
        authoring_runtime_validation as module,
        bundle_author_v2,
        hosted_entrypoint,
        process_preflight,
        scenario_tools,
    )
    from fi.alk.harness.scenario import Scenario

    authoring = tmp_path / "authoring"
    source = tmp_path / "source"
    authoring.mkdir()
    source.mkdir()
    secrets = tmp_path / "execution-secrets.json"
    secrets.write_text("{}")
    provider = SimpleNamespace(
        provision=AsyncMock(return_value=[SimpleNamespace(endpoints={}, world_index=0)]),
        reset=AsyncMock(),
        close=AsyncMock(),
    )
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "_runtime_provider", lambda *args, **kwargs: provider)
    monkeypatch.setattr(module, "play_this_attempt", AsyncMock())
    monkeypatch.setenv("ALK_HELD_CASE_ROUNDS", "0")  # no live proof here, so every case would go back to its writer

    def run(scenarios, *, state=None, sqlite_tables=(), hosted=None, world=None, generic=True, repaired=()):
        """Each item of ``repaired`` is what one repair turn writes: a scenario's setup and ready by key. A turn past
        the last one fails."""
        scenarios = dict(scenarios)
        turns = iter(repaired)
        if state is not None:
            (authoring / "state.json").write_text(json.dumps(state))
        with sqlite3.connect(authoring / "world.sqlite") as connection:
            for table in sqlite_tables:
                connection.execute(f"CREATE TABLE {table} (id TEXT)")

        def compile_bundle(*, output, **kwargs):
            for key, (setup, ready) in scenarios.items():
                folder = output / "scenarios" / key
                (folder / "checks").mkdir(parents=True)
                (folder / "scenario.json").write_text(
                    json.dumps({"scenario_key": key, "sub_goals": ["works"], "instruction": "test"})
                )
                (folder / "setup.py").write_text(setup)
                (folder / "ready.py").write_text(ready)
                (folder / "checks" / "works.py").write_text("def check(world, calls):\n    return True\n")
            (output / "contract.json").write_text('{"modality":"chat","tools":[]}')
            return SimpleNamespace(
                runtime=BundleRuntimeV2(kind=RuntimeKindV2.PROCESS, evidence_seam=EvidenceSeam.HTTP_TOOL)
            )

        async def create(*args, **kwargs):
            return world or _HostedTables({name: list(rows) for name, rows in (hosted or {}).items()})

        monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
        monkeypatch.setattr(
            hosted_entrypoint, "ProcessWorldFactory", lambda *args: SimpleNamespace(create=create)
        )
        validated = SimpleNamespace(
            job_id="validation-adopted-state",
            agent=SimpleNamespace(secret_refs={}),
            scenario_count=len(scenarios),
            seed=0,
            runtime=SimpleNamespace(cpu_units=1, memory_mb=4096),
            metadata={},
        )
        repairs = []

        async def validate(_job, source, authoring):
            return await validate_once(
                validated, source, authoring, secrets_path=secrets, local_runtime=True, skip_invariants=True
            )

        async def repair(phase, guidance):
            assert phase == "scenarios"
            repairs.append(guidance)
            turn = next(turns, None)
            if turn is None:
                return 1
            scenarios.update(turn)
            (authoring / "suite.json").write_text(json.dumps(scenarios))
            return 0

        def suite(_authoring):
            return [
                Scenario(name=key, scenario_key=key, sub_goals=["works"], setup_code=setup, ready_code=ready)
                for key, (setup, ready) in scenarios.items()
            ]

        monkeypatch.setattr(scenario_tools, "load_scenarios", suite)
        monkeypatch.setattr(scenario_tools, "write_scenarios", lambda *_args: None)
        job = SimpleNamespace(metadata={"generic_harness_v1": generic}, scenario_count=len(scenarios))
        try:
            asyncio.run(validate_and_repair(job, source, authoring, validate=validate, repair=repair))
        except (RuntimeValidationError, ValueError) as error:  # a rejected repair is a ValueError
            return error, repairs
        return None, repairs

    return run


@pytest.mark.parametrize("generic", [True, False])
@pytest.mark.parametrize(
    ("setup", "ready", "hosted", "cause"),
    [
        pytest.param(
            "", READY_CUSTOMERS, {"tickets": []}, "(ready precondition did not hold)", id="ready-is-false"
        ),
        pytest.param(
            "",
            "def ready(world):\n    return None if world.state()['customers']['C-1'] else 'missing'\n",
            {"tickets": []},
            "(ready: ready_broken: ",
            id="ready-raises",
        ),
        pytest.param(
            "def setup(world):\n    world.put('customers', {'name': 'Bo'}, key='C-2')\n",
            "",
            {"tickets": []},
            "(setup: world_usage: ",
            id="setup-raises",
        ),
        pytest.param("", READY_CUSTOMERS, {}, "(ready: world_unavailable: ", id="no-tables-at-all"),
        pytest.param(
            "",
            "def ready(world):\n"
            "    s = world.state() or {}\n"
            "    return None if s['customers']['C-1'] and s['tickets'] else 'missing'\n",
            {"tickets": []},
            "(ready: ready_broken: ",
            id="ready-needs-a-table-too",
        ),
        pytest.param(
            "",
            "def ready(world):\n"
            "    s = world.state()\n"
            "    s = s['customers']\n"
            "    return None if 'C-1' in s else 'missing'\n",
            {},
            "(ready: world_unavailable: ",
            id="no-tables-and-the-name-is-used-again",
        ),
    ],
)
def test_a_scenario_that_still_needs_the_agents_own_state_after_repair_stops_the_build(
    validate_scenarios, generic, setup, ready, hosted, cause
):
    rewritten = [{"refund": tuple(code and f"{code}# try {turn}\n" for code in (setup, ready))} for turn in (1, 2)]
    error, repairs = validate_scenarios(
        {"refund": (setup, ready)}, state=CUSTOMERS, hosted=hosted, generic=generic, repaired=rewritten
    )

    why = "refund: adopted_state_not_hosted: the scenario uses customers, which the agent keeps in its own state"
    assert [why in guidance and cause in guidance for guidance in repairs] == [True, True]
    assert why in str(error) and cause in str(error)
    assert error.failure.code == "adopted_state_not_hosted"
    assert error.failure.domain.value == "environment"
    assert error.failure.retryable is False


NEEDS_NOTHING = ("", "def ready(world):\n    return None\n")


@pytest.mark.parametrize("generic", [True, False])
@pytest.mark.parametrize(
    "repaired",
    [
        pytest.param([{"refund": NEEDS_NOTHING}], id="first-turn"),
        pytest.param(
            [
                {"refund": ("", "def ready(world):\n    return None if world.state()['customers'] else 'none'\n")},
                {"refund": NEEDS_NOTHING},
            ],
            id="second-turn",
        ),
    ],
)
def test_a_repair_that_takes_the_agents_own_state_out_of_ready_lets_the_build_finish(
    validate_scenarios, generic, repaired
):
    error, repairs = validate_scenarios(
        {"refund": ("", READY_CUSTOMERS)}, state=CUSTOMERS, generic=generic, repaired=repaired
    )

    assert error is None
    assert len(repairs) == len(repaired)


@pytest.mark.parametrize(
    ("turn", "rejected"),
    [
        pytest.param({}, "scenario_repair_no_material_change", id="nothing-changed"),
        pytest.param({"other": NEEDS_NOTHING}, "scenario_repair_count_mismatch", id="a-scenario-too-many"),
    ],
)
def test_a_repair_that_is_rejected_each_time_ends_the_build_with_the_rejection(
    validate_scenarios, capsys, turn, rejected
):
    """Not with a `RuntimeValidationError`: that ends the build for good, and a second attempt can still finish it."""
    error, repairs = validate_scenarios({"refund": ("", READY_CUSTOMERS)}, state=CUSTOMERS, repaired=[turn] * 3)

    assert len(repairs) == 3
    assert "adopted_state_not_hosted: the scenario uses customers" in repairs[0]
    assert "adopted_state_not_hosted: the scenario uses customers" in capsys.readouterr().out
    assert type(error) is ValueError
    assert str(error) == rejected


@pytest.mark.parametrize(
    ("ready", "world"),
    [
        pytest.param(
            READY_CUSTOMERS,
            {"state": CUSTOMERS, "sqlite_tables": ("customers",), "hosted": {"customers": []}},
            id="the-world-database-holds-it",
        ),
        pytest.param(
            READY_CUSTOMERS,
            {"state": CUSTOMERS, "hosted": {"customers": []}},
            id="only-the-hosted-database-holds-it",
        ),
        pytest.param(READY_TICKETS, {"hosted": {"tickets": []}}, id="no-frozen-state"),
        pytest.param(READY_TICKETS, {"state": CUSTOMERS, "hosted": {"tickets": []}}, id="unrelated-collection"),
    ],
)
def test_any_other_ready_failure_still_goes_to_repair(validate_scenarios, ready, world):
    error, repairs = validate_scenarios({"refund": ("", ready)}, **world)

    assert len(repairs) == 1
    assert "adopted_state_not_hosted" not in repairs[0]
    assert error.failure.code == "ready_not_ready"


_OPEN_TICKET = "[t for t in s['tickets'] if t['customer'] == 'C-1']"


@pytest.mark.parametrize("generic", [True, False])
@pytest.mark.parametrize(
    ("setup", "ready"),
    [
        pytest.param("", f"    s = world.state() or {{}}\n    return bool({_OPEN_TICKET})\n", id="a-field-has-the-name"),
        pytest.param(
            "",
            "    for name, rows in world.state().items():\n"
            "        if name == 'tickets' and any(t['customer'] == 'C-1' for t in rows):\n"
            "            return None\n"
            "    return 'no ticket'\n",
            id="a-walk-that-picks-a-table",
        ),
        pytest.param(
            "",
            "    return any(t['customer'] == 'C-1' for rows in world.state().values() for t in rows)\n",
            id="a-walk-over-everything",
        ),
        pytest.param(
            "",
            "    s = world.state()\n    s = s['tickets'][-1]\n    return s['status'] == 'open'\n",
            id="the-name-is-used-again",
        ),
        pytest.param(
            "",
            "    def last(s, name):\n"
            "        return s[name][-1]\n"
            "    return last(world.state(), 'tickets')['status'] == 'open'\n",
            id="the-state-goes-to-a-helper",
        ),
        pytest.param(
            "",
            "    def rows(s):\n"
            "        return [row for held in s.values() for row in held]\n"
            "    return any(t['customer'] == 'C-1' for t in rows(world.state()))\n",
            id="a-helper-walks-over-everything",
        ),
        pytest.param(
            "",
            f"    s = world.state()\n    most = s.get('status', {{}}).get('most', 5)\n    return 0 < len({_OPEN_TICKET}) < most\n",
            id="a-lookup-with-a-default",
        ),
        pytest.param(
            "",
            f"    s = world.state()\n    most = s['status']['most'] if 'status' in s else 5\n    return 0 < len({_OPEN_TICKET}) < most\n",
            id="a-lookup-behind-a-guard",
        ),
        pytest.param(
            "",
            f"    s = world.state()\n    return bool({_OPEN_TICKET} or s['customer']['C-1'])\n",
            id="a-lookup-that-is-one-of-two-ways",
        ),
        pytest.param(
            "",
            "    s = world.state()\n"
            "    try:\n"
            "        rows = s['tickets']\n"
            "    except KeyError:\n"
            "        rows = s['customer']\n"
            "    return any(t['customer'] == 'C-1' for t in rows)\n",
            id="a-lookup-that-is-the-fallback",
        ),
        pytest.param(
            "",
            "    most = world.state().get('status', {}).get('most', 5)\n"
            "    return bool(world.query(f'SELECT * FROM tickets LIMIT {most}'))\n",
            id="the-table-is-read-with-sql",
        ),
        pytest.param(
            "def setup(world):\n    world.state().get('status')\n",
            f"    s = world.state()\n    return bool({_OPEN_TICKET})\n",
            id="only-setup-looks-it-up",
        ),
    ],
)
def test_a_ready_that_waits_for_a_hosted_row_is_repaired(validate_scenarios, generic, setup, ready):
    tickets = [{"customer": "C-9", "status": "closed"}]
    ready = "def ready(world):\n" + ready
    adds_the_row = "def setup(world):\n    world.put('tickets', {'customer': 'C-1', 'status': 'open'})\n"

    class World(_HostedTables):
        def query(self, _sql):
            return [ticket for ticket in tickets if ticket["status"] == "open"]

    error, repairs = validate_scenarios(
        {"refund": (setup, ready)},
        state={"customer": {"C-1": {"name": "Ada"}}, "status": {"most": 5}},
        world=World({"tickets": tickets}),
        generic=generic,
        repaired=[{"refund": (adds_the_row, ready)}],
    )

    assert error is None
    assert len(repairs) == 1
    assert "adopted_state_not_hosted" not in repairs[0]


def test_a_ready_failure_goes_to_repair_when_the_hosted_tables_cannot_be_listed(validate_scenarios):
    class Unreachable(_HostedTables):
        def _visible_tables(self):
            raise ConnectionError("database is gone")

    error, repairs = validate_scenarios(
        {"refund": ("", READY_CUSTOMERS)}, state=CUSTOMERS, world=Unreachable({"tickets": []})
    )

    assert len(repairs) == 1
    assert error.failure.code == "ready_not_ready"


def test_the_tables_of_a_real_hosted_world_are_not_reported_as_missing(tmp_path):
    import random

    from fi.alk.harness.authoring_runtime_validation import _adopted_state_error
    from fi.alk.harness.scenario_source import _compile_entry
    from fi.alk.harness.world.handle import HostedWorld

    (tmp_path / "state.json").write_text(json.dumps(CUSTOMERS))
    scenario = SimpleNamespace(
        scenario_key="refund",
        setup=_compile_entry("", label="setup", entry="setup", defer_execution=True),
        ready=_compile_entry(READY_CUSTOMERS, label="ready", entry="ready", defer_execution=True),
    )

    def error_with(table, code="ready_not_ready"):
        store = SimpleNamespace(query=lambda _sql, _params=(): [{"tablename": table}])
        world = HostedWorld(store, 0, random.Random(0), {table: 0})
        return asyncio.run(
            _adopted_state_error(world, tmp_path, scenario, phase="ready", code=code, detail="not held")
        )

    assert error_with("tickets").failure.code == "adopted_state_not_hosted"
    assert error_with("customers") is None
    assert error_with("tickets", code="ready_timeout") is None


def test_a_world_whose_scenarios_hold_is_not_stopped_for_its_frozen_state(validate_scenarios):
    error, repairs = validate_scenarios(
        {"refund": ("", READY_TICKETS)}, state=CUSTOMERS, hosted={"tickets": [{"id": "T-1"}]}
    )

    assert error is None
    assert repairs == []


@pytest.mark.parametrize("generic", [True, False])
@pytest.mark.parametrize(
    ("repaired", "code"),
    [
        pytest.param([], "adopted_state_not_hosted", id="neither"),
        pytest.param([{"b_refund": NEEDS_NOTHING}], "ready_not_ready", id="the-one-on-agent-state"),
        pytest.param([{"a_ticket": NEEDS_NOTHING}], "adopted_state_not_hosted", id="the-one-on-a-table"),
        pytest.param([{"a_ticket": NEEDS_NOTHING}, {"b_refund": NEEDS_NOTHING}], None, id="both-one-by-one"),
    ],
)
def test_scenarios_that_fail_together_are_repaired_together(validate_scenarios, generic, repaired, code):
    error, repairs = validate_scenarios(
        {"a_ticket": ("", READY_TICKETS), "b_refund": ("", READY_CUSTOMERS)},
        state=CUSTOMERS,
        hosted={"tickets": []},
        generic=generic,
        repaired=repaired,
    )

    assert "a_ticket: ready" in repairs[0] and "b_refund: adopted_state_not_hosted" in repairs[0]
    assert (error.failure.code if error else None) == code


@pytest.mark.parametrize(
    ("body", "used"),
    [
        ("return world.state()['orders']", ("orders",)),
        ("return (world.state() or {}).get('orders')", ("orders",)),
        ("state = world.state()\n    return 'orders' in state", ("orders",)),
        ("state = world.state()\n    return [state[name] for name in ('orders', 'tickets')]", ("orders",)),
        ("return rows(world.state(), 'orders')", ("orders",)),
        ("return rows(world.state(), 'tickets')", ()),
        ("state = world.state().copy()\n    return state['tickets']", ()),
        ("return world.change('orders', 'O-1', {'status': 'late'})", ("orders",)),
        ("return [name for name, held in world.state().items() if not held]", ("orders", "status")),
        ("state = world.state()\n    return state['tickets'] or f'only {list(state.keys())}'", ()),
        ("return world.state()['tickets'][0]['status'] == 'open'", ()),
        ("return world.calls", ()),
        ("return (", ()),
    ],
)
def test_the_collections_a_scenario_uses_are_read_from_its_code(body, used):
    from fi.alk.harness.adopted_state import collections_used

    assert collections_used(f"def ready(world):\n    {body}\n", frozenset({"orders", "status"})) == used


@pytest.mark.parametrize(
    ("body", "used"),
    [
        ("return world.state().get('orders')", ("orders",)),
        ("return world.state()['orders'] and world.state()['tickets']", ("orders",)),
        ("return world.state('orders') and world.state('tickets')", ("orders",)),
        ("state = world.state()\n    state = world.state() or {}\n    return state['orders']", ("orders",)),
        ("world.put('tickets', {})\n    world.put('orders', {})", ("orders",)),
        ("return world.state().get('orders') or world.state()['tickets']", ()),
        ("return world.state().get('orders') or world.query('select 1 from public.TICKETS')", ()),
        ("return world.state().get('orders') or 'no tickets_old'", ("orders",)),
        ("s = world.state()\n    return s['tickets'] or s['orders']", ()),
        ("s = world.state()\n    if not s['tickets']:\n        return s['orders']", ()),
        ("s = world.state()\n    if 'orders' not in s:\n        return s['tickets']\n    return s['orders']", ()),
        ("s = world.state()\n    if not s['tickets']:\n        return 'none'\n    return s['orders']", ("orders",)),
        ("s = world.state()\n    try:\n        s['orders']\n    except KeyError:\n        return s['tickets']", ()),
        ("s = world.state()\n    try:\n        s['tickets']\n    except KeyError:\n        return s['orders']", ()),
        ("s = world.state()\n    match s['tickets']:\n        case []:\n            return s['orders']", ()),
        ("state = world.state() and world.calls\n    return state['orders']", ()),
        ("return rows(world.state(), 'orders')", ()),
        ("return list(world.state())", ()),
    ],
)
def test_a_hosted_table_leaves_only_the_collections_the_code_cannot_do_without(body, used):
    from fi.alk.harness.adopted_state import collections_used

    source = f"def ready(world):\n    {body}\n"
    assert collections_used(source, frozenset({"orders", "status"}), frozenset({"tickets"})) == used


def test_the_message_names_at_most_ten_collections():
    from fi.alk.harness.adopted_state import not_carried_message

    message = not_carried_message([f"c{index:02d}" for index in range(12)])

    assert "c09 and 2 more, which" in message
    assert "c10" not in message
