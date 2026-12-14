from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.contract import (
    AgentContract,
    DataStore,
    Runtime,
    RuntimeInterface,
    ToolEntry,
    ToolSpec,
)
from fi.alk.harness.source_discovery import (
    _action_schema,
    _json_type,
    compose_source_models,
    discover_code_source_model,
    discover_source_schema_and_seed_evidence,
)
from fi.alk.harness.source_model import (
    LogicalType,
    SourceColumn,
    SourceModel,
    SourceTable,
)

DIGEST = "sha256:" + "a" * 64


def test_language_numeric_union_discovers_number_independent_of_order() -> None:
    assert _json_type("int | float") == {"type": "number"}
    assert _json_type("float | int") == {"type": "number"}


def test_allowed_values_override_conflicting_inferred_type() -> None:
    tool = ToolSpec(
        name="book_business_center",
        args=("service",),
        arg_types={"service": "integer"},
        arg_values={"service": ["meeting_room", "secretarial"]},
    )

    assert _action_schema(tool)["properties"]["service"] == {
        "enum": ["meeting_room", "secretarial"]
    }


def test_discovers_framework_neutral_process_interface_and_actions(
    tmp_path: Path,
) -> None:
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    contract = AgentContract(
        agent="graph-worker",
        tools=(
            ToolSpec(
                name="lookup",
                args=("account_id",),
                arg_types={"account_id": "str"},
            ),
        ),
        tool_entrypoints=(
            ToolEntry(
                tool="lookup",
                mode="import",
                module="agent.tools",
                callable="lookup",
            ),
        ),
        runtime=Runtime(
            language="python",
            command=("python", "-m", "agent"),
            interface=RuntimeInterface(
                kind="http", protocol="fi.alk", port=8080, path="/invoke"
            ),
        ),
    )

    model = discover_code_source_model(tmp_path, contract, source_digest=DIGEST)

    assert model.engine == "none"
    assert model.processes[0].command == ("python", "-m", "agent")
    assert model.interfaces[0].protocol == "fi.alk"
    assert model.interfaces[0].endpoint == "/invoke"
    assert model.actions[0].implementation_ref == "agent.tools:lookup"
    assert model.actions[0].input_schema["required"] == ["account_id"]
    rendered = model.model_dump_json().lower()
    assert "retell" not in rendered
    assert "livekit" not in rendered
    assert "voice" not in rendered
    assert "langgraph" not in rendered


def test_composes_code_and_state_discovery_without_losing_either() -> None:
    code = SourceModel.create(source_digest=DIGEST, engine="none")
    state = SourceModel.create(
        source_digest=DIGEST,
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
                primary_key=("id",),
            ),
        ),
    )

    combined = compose_source_models(code, state)

    assert combined.engine == "postgres"
    assert combined.tables[0].name == "accounts"


def test_composition_rejects_different_source_revisions() -> None:
    code = SourceModel.create(source_digest=DIGEST, engine="none")
    state = SourceModel.create(source_digest="sha256:" + "b" * 64, engine="none")

    with pytest.raises(ValueError, match="source_model_digest_conflict"):
        compose_source_models(code, state)


def test_discover_source_schema_and_seed_evidence_tracks_sql_python_data_and_compose_mounts(
    tmp_path: Path,
) -> None:
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "schema.sql").write_text(
        "CREATE TABLE orders (id INT PRIMARY KEY);\n", encoding="utf-8"
    )
    (tmp_path / "db" / "init.sql").write_text(
        "CREATE TABLE audit (id INT);\n", encoding="utf-8"
    )
    (tmp_path / "db" / "seed.py").write_text("SEED = [1, 2]\n", encoding="utf-8")
    (tmp_path / "sql").mkdir()
    (tmp_path / "sql" / "01_views.sql").write_text(
        "CREATE VIEW v AS SELECT 1;\n", encoding="utf-8"
    )
    (tmp_path / "alembic" / "versions").mkdir(parents=True)
    (tmp_path / "alembic" / "versions" / "001_init.py").write_text(
        "def upgrade(): pass\n", encoding="utf-8"
    )
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "002_idx.py").write_text(
        "def upgrade(): pass\n", encoding="utf-8"
    )
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "orders.json").write_text('[{"id": 1}]\n', encoding="utf-8")
    (tmp_path / "init").mkdir()
    (tmp_path / "init" / "01_boot.sql").write_text(
        "CREATE TABLE boot (id INT);\n", encoding="utf-8"
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n"
        "    volumes:\n"
        "      - ./init/01_boot.sql:/docker-entrypoint-initdb.d/01_boot.sql:ro\n"
        "      - ./db/schema.sql:/docker-entrypoint-initdb.d/00_schema.sql:ro\n",
        encoding="utf-8",
    )
    contract = AgentContract(agent="ops")

    migrations, seeds = discover_source_schema_and_seed_evidence(tmp_path, contract)
    mig_map = {item.path: item.kind for item in migrations}
    seed_map = {item.path: item.kind for item in seeds}

    assert mig_map == {
        "alembic/versions/001_init.py": "migration",
        "db/init.sql": "schema",
        "db/schema.sql": "compose_init",
        "init/01_boot.sql": "compose_init",
        "migrations/002_idx.py": "migration",
        "sql/01_views.sql": "schema",
    }
    assert seed_map == {
        "db/seed.py": "seed",
        "seed/orders.json": "seed",
    }

    # Removing Compose initdb mounts changes the manifest (01_boot.sql disappears and
    # db/schema.sql drops from compose_init to schema).
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  db:\n    image: postgres:16\n", encoding="utf-8"
    )
    after_migrations, after_seeds = discover_source_schema_and_seed_evidence(
        tmp_path, contract
    )
    assert (after_migrations, after_seeds) != (migrations, seeds)
    assert {item.path: item.kind for item in after_migrations}.get("db/schema.sql") == "schema"
    assert "init/01_boot.sql" not in {item.path for item in after_migrations}


def test_discover_source_schema_distinguishes_sql_seeded_store_vs_ddl_only_loader(
    tmp_path: Path,
) -> None:
    # Order-Ops shape: schema_from=data/seed.sql + loader_module=store -> store.py is NOT tracked.
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "seed.sql").write_text(
        "CREATE TABLE orders (id INT);\nINSERT INTO orders VALUES (1);\n",
        encoding="utf-8",
    )
    (tmp_path / "store.py").write_text("def init_db(): pass\n", encoding="utf-8")
    sql_seeded = AgentContract(
        agent="ops",
        data_store=DataStore(
            kind="sqlite", schema_from="data/seed.sql", loader_module="store"
        ),
    )
    migs, seeds = discover_source_schema_and_seed_evidence(tmp_path, sql_seeded)
    assert migs == ()
    assert [item.path for item in seeds] == ["data/seed.sql"]

    # DDL-only schema.sql (no SQL/data seeds) + loader_module=store -> store.py IS tracked as loader.
    (tmp_path / "data" / "seed.sql").unlink()
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "schema.sql").write_text(
        "CREATE TABLE orders (id INT);\n", encoding="utf-8"
    )
    ddl_only = AgentContract(
        agent="ops",
        data_store=DataStore(
            kind="sqlite", schema_from="db/schema.sql", loader_module="store"
        ),
    )
    migs2, seeds2 = discover_source_schema_and_seed_evidence(tmp_path, ddl_only)
    assert [item.path for item in migs2] == ["db/schema.sql"]
    assert [(item.path, item.kind) for item in seeds2] == [("store.py", "loader")]


def test_discover_code_source_model_populates_manifest_and_compose_preserves_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "schema.sql").write_text(
        "CREATE TABLE accounts (id INT PRIMARY KEY);\n", encoding="utf-8"
    )
    code = discover_code_source_model(
        tmp_path, AgentContract(agent="ops"), source_digest=DIGEST
    )
    assert code.schema_manifest_complete is True
    assert [item.path for item in code.migrations] == ["db/schema.sql"]

    state = SourceModel.create(source_digest=DIGEST, engine="postgres")
    combined = compose_source_models(code, state)
    assert combined.schema_manifest_complete is True
    assert combined.migrations == code.migrations


def test_discover_source_schema_fails_closed_on_symlinked_migration(
    tmp_path: Path,
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.sql"
    outside.write_text("CREATE TABLE leak (id INT);\n", encoding="utf-8")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001.sql").symlink_to(outside)
    with pytest.raises(ValueError, match="source_schema_symlink"):
        discover_source_schema_and_seed_evidence(tmp_path, AgentContract(agent="ops"))


def test_discover_source_schema_accepts_ordered_list_of_paths(tmp_path: Path) -> None:
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "01_roles.sql").write_text(
        "CREATE ROLE reader;\n", encoding="utf-8"
    )
    (tmp_path / "db" / "00_schema.sql").write_text(
        "CREATE TABLE accounts (id INT PRIMARY KEY);\n", encoding="utf-8"
    )
    contract = AgentContract(
        agent="ops",
        data_store=DataStore(
            kind="postgres",
            schema_from=["db/01_roles.sql", "db/00_schema.sql"],
        ),
    )
    migs, seeds = discover_source_schema_and_seed_evidence(tmp_path, contract)
    assert seeds == ()
    assert {item.path for item in migs} == {"db/00_schema.sql", "db/01_roles.sql"}


@pytest.mark.parametrize(
    "bad_schema_from",
    [
        "db/00_schema.sql and db/01_roles.sql",
        "db/00_schema.sql, db/01_roles.sql",
        "db/00_schema.sql; db/01_roles.sql",
    ],
)
def test_discover_source_schema_rejects_multipath_string_with_guidance(
    tmp_path: Path, bad_schema_from: str
) -> None:
    contract = AgentContract(
        agent="ops",
        data_store=DataStore(kind="postgres", schema_from=bad_schema_from),
    )
    with pytest.raises(ValueError, match="one path per entry; give a list"):
        discover_source_schema_and_seed_evidence(tmp_path, contract)
