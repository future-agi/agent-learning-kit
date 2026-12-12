"""Tests for compile-time live schema hooks (H1, H2a, H2b) and ddl.py bypass pin."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from fi.alk.harness import bundle_author_v2
from fi.alk.harness.bundle_author_v2 import (
    AlembicSchemaUnsupported,
    BundleAuthorError,
    _adopted_seed_sql,
    _generic_postgres_seed_artifacts,
)
from fi.alk.harness.source_schema import ddl as source_schema_ddl
from fi.alk.harness.source_schema import live
from fi.alk.harness.source_schema.live import (
    CAPTURED,
    CAPTURED_META,
    MigrationPlan,
    MigrationTool,
    source_digest,
)

GOLDEN_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "golden_repos"


def _write_capture(
    authoring: Path,
    source: Path,
    *,
    plan: MigrationPlan,
    sql_text: str,
    digest_override: str | None = None,
) -> None:
    sql_path = authoring / CAPTURED
    meta_path = authoring / CAPTURED_META
    sql_path.parent.mkdir(parents=True, exist_ok=True)
    sql_path.write_text(sql_text, encoding="utf-8")
    meta = {
        "schema_version": 1,
        "tool": plan.tool.value,
        "cwd": plan.cwd,
        "argv": list(plan.argv) if plan.argv is not None else None,
        "sql_files": list(plan.sql_files),
        "reads": list(plan.reads),
        "source_digest": digest_override or source_digest(source, plan),
        "pg_major": 16,
        "tables": ["items"],
        "bookkeeping": ["alembic_version"],
    }
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _write_world_ir(authoring: Path) -> None:
    world_ir = authoring / "generic-harness" / "world-ir.json"
    world_ir.parent.mkdir(parents=True, exist_ok=True)
    world_ir.write_text(
        json.dumps({"schema_version": 1, "tables": {"items": []}}),
        encoding="utf-8",
    )


def _write_world_sqlite(authoring: Path) -> None:
    db_path = authoring / "world.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE fallback_tbl (id INTEGER PRIMARY KEY, label TEXT);")
        conn.commit()
    finally:
        conn.close()


def test_alembic_unsupported_refuses_without_capture_and_compiles_with_matching_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    shutil.copytree(GOLDEN_FIXTURES / "alembic_unsupported_typedecorator", source)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    staging = tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    _write_world_ir(authoring)

    contract = {
        "modality": "chat",
        "data_store": {"kind": "postgres"},
        "tools": [{"name": "get_item", "args": ["id"]}],
    }

    # Without capture: refuses with exact original message via AlembicSchemaUnsupported.
    with pytest.raises(
        AlembicSchemaUnsupported, match="^source_schema_alembic_unsupported:"
    ):
        _adopted_seed_sql(authoring, source=source, contract=contract)
    with pytest.raises(
        AlembicSchemaUnsupported, match="^source_schema_alembic_unsupported:"
    ):
        _generic_postgres_seed_artifacts(
            authoring, staging, source=source, contract=contract, prefix=""
        )

    # Pin: captured SQL with $$ PL/pgSQL body NEVER passes through source_schema/ddl.py.
    def _forbid_ddl(*_args, **_kwargs):
        raise AssertionError(
            "captured SQL must never pass through source_schema/ddl.py"
        )

    monkeypatch.setattr(source_schema_ddl, "documented_ddl_statements", _forbid_ddl)
    monkeypatch.setattr(bundle_author_v2, "_documented_ddl_statements", _forbid_ddl)

    captured_sql = (
        "CREATE FUNCTION public.bump() RETURNS trigger LANGUAGE plpgsql AS $$\n"
        "BEGIN RETURN NEW; END;\n"
        "$$;\n"
        "CREATE TABLE public.items (id integer NOT NULL, tag text NOT NULL);\n"
    )
    plan = MigrationPlan(
        tool=MigrationTool.ALEMBIC,
        cwd=".",
        argv=live._TOOL_ARGV[MigrationTool.ALEMBIC],
        sql_files=(),
        runs_repo_code=True,
        reads=("alembic/versions/001_custom.py",),
    )
    _write_capture(authoring, source, plan=plan, sql_text=captured_sql)

    monkeypatch.setenv("ALK_FEATURE_LIVE_SCHEMA", "1")
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    adopted_sql, adopted_sources = _adopted_seed_sql(
        authoring, source=source, contract=contract
    )
    assert "CREATE TABLE public.items" in adopted_sql
    assert "BEGIN RETURN NEW; END;" in adopted_sql
    assert "source/alembic#live-capture" in adopted_sources

    migrations, _seed_files, adopted = _generic_postgres_seed_artifacts(
        authoring, staging, source=source, contract=contract, prefix="-- prefix\n"
    )
    assert migrations == ["seed/source-schema.sql"]
    assert "source/alembic#live-capture" in adopted
    sealed_sql = (staging / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE public.items" in sealed_sql
    assert "BEGIN RETURN NEW; END;" in sealed_sql

    # Stale digest (editing the revision file) causes refusal again.
    rev = source / "alembic" / "versions" / "001_custom.py"
    rev.write_text(rev.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    with pytest.raises(
        AlembicSchemaUnsupported, match="^source_schema_alembic_unsupported:"
    ):
        _adopted_seed_sql(authoring, source=source, contract=contract)
    with pytest.raises(
        AlembicSchemaUnsupported, match="^source_schema_alembic_unsupported:"
    ):
        _generic_postgres_seed_artifacts(
            authoring, staging, source=source, contract=contract, prefix=""
        )


def test_h2a_and_h2b_only_consult_capture_on_refusing_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # H2a: postgres store with tools and no static schema -> refuses without capture, succeeds with capture.
    source = tmp_path / "src_h2a"
    (source / "migrations").mkdir(parents=True)
    (source / "migrations" / "001_init.sql").write_text("-- custom\n", encoding="utf-8")
    # Note: db/schema.sql absent so static _source_schema_artifacts returns [].
    authoring = tmp_path / "auth_h2a"
    _write_world_ir(authoring)
    staging = tmp_path / "stage_h2a"
    (staging / "seed").mkdir(parents=True)
    contract = {
        "modality": "chat",
        "data_store": {"kind": "postgres"},
        "tools": [{"name": "lookup", "args": ["id"]}],
    }

    with pytest.raises(
        BundleAuthorError,
        match="^generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found$",
    ):
        _generic_postgres_seed_artifacts(
            authoring, staging, source=source, contract=contract, prefix=""
        )

    monkeypatch.setenv("ALK_FEATURE_LIVE_SCHEMA", "1")
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    plan = live.detect(source, contract)[0]
    _write_capture(
        authoring,
        source,
        plan=plan,
        sql_text="CREATE TABLE public.captured_h2a (id integer PRIMARY KEY);\n",
    )
    _generic_postgres_seed_artifacts(
        authoring, staging, source=source, contract=contract, prefix=""
    )
    assert "captured_h2a" in (staging / "seed" / "source-schema.sql").read_text(
        encoding="utf-8"
    )

    # H2b: tool-free store with ONLY canonical world-ir.json (no world.sqlite) -> refuses at H2b without capture.
    source_h2b = tmp_path / "src_h2b"
    (source_h2b / "migrations").mkdir(parents=True)
    (source_h2b / "migrations" / "001_init.sql").write_text(
        "SELECT 1;\n", encoding="utf-8"
    )
    auth_h2b = tmp_path / "auth_h2b"
    _write_world_ir(auth_h2b)
    stage_h2b = tmp_path / "stage_h2b"
    (stage_h2b / "seed").mkdir(parents=True)
    contract_h2b = {
        "modality": "chat",
        "data_store": {"kind": "postgres"},
        "tools": [],
    }
    with pytest.raises(
        BundleAuthorError,
        match="^generic_pipeline_source_schema_required: canonical World IR requires source-owned schema metadata$",
    ):
        _generic_postgres_seed_artifacts(
            auth_h2b, stage_h2b, source=source_h2b, contract=contract_h2b, prefix=""
        )

    plan_h2b = live.detect(source_h2b, contract_h2b)[0]
    _write_capture(
        auth_h2b,
        source_h2b,
        plan=plan_h2b,
        sql_text="CREATE TABLE public.captured_h2b (id integer PRIMARY KEY);\n",
    )
    _generic_postgres_seed_artifacts(
        auth_h2b, stage_h2b, source=source_h2b, contract=contract_h2b, prefix=""
    )
    assert "captured_h2b" in (stage_h2b / "seed" / "source-schema.sql").read_text(
        encoding="utf-8"
    )

    # When static schema already exists, live.captured is NEVER consulted.
    src_static = tmp_path / "src_static"
    (src_static / "db").mkdir(parents=True)
    (src_static / "db" / "schema.sql").write_text(
        "CREATE TABLE public.static_only (id integer PRIMARY KEY);\n",
        encoding="utf-8",
    )
    auth_static = tmp_path / "auth_static"
    _write_world_ir(auth_static)
    stage_static = tmp_path / "stage_static"
    (stage_static / "seed").mkdir(parents=True)

    called = False

    def _boom(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError(
            "live.captured must not be called when static schema exists"
        )

    monkeypatch.setattr(live, "captured", _boom)
    _generic_postgres_seed_artifacts(
        auth_static, stage_static, source=src_static, contract=contract, prefix=""
    )
    assert called is False
    assert "static_only" in (stage_static / "seed" / "source-schema.sql").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("label", "contract", "allow_harness_owned"),
    [
        (
            "embedded",
            {
                "modality": "chat",
                "data_store": {"kind": "sqlite"},
                "tools": [{"name": "lookup", "args": ["id"]}],
            },
            False,
        ),
        (
            "tool_free",
            {
                "modality": "chat",
                "data_store": {"kind": "postgres"},
                "tools": [],
            },
            False,
        ),
        (
            "harness_owned",
            {
                "modality": "chat",
                "data_store": {"kind": "postgres"},
                "tools": [{"name": "lookup", "args": ["id"]}],
            },
            True,
        ),
    ],
)
def test_embedded_tool_free_and_harness_owned_ignore_stray_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    contract: dict,
    allow_harness_owned: bool,
) -> None:
    source = tmp_path / f"src_{label}"
    (source / "migrations").mkdir(parents=True)
    (source / "migrations" / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    authoring = tmp_path / f"auth_{label}"
    authoring.mkdir()
    _write_world_sqlite(authoring)
    monkeypatch.setenv("ALK_FEATURE_LIVE_SCHEMA", "1")
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    plan = live.detect(source, contract)[0]
    _write_capture(
        authoring,
        source,
        plan=plan,
        sql_text="CREATE TABLE public.stray_captured_table (id integer PRIMARY KEY);\n",
    )
    staging = tmp_path / f"stage_{label}"
    (staging / "seed").mkdir(parents=True)

    _generic_postgres_seed_artifacts(
        authoring,
        staging,
        source=source,
        contract=contract,
        prefix="",
        allow_harness_owned_schema=allow_harness_owned,
    )
    sealed = (staging / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert "stray_captured_table" not in sealed
    assert "fallback_tbl" in sealed


def test_captured_returns_empty_when_live_schema_feature_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    shutil.copytree(GOLDEN_FIXTURES / "alembic_unsupported_typedecorator", source)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    staging = tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    _write_world_ir(authoring)

    plan = MigrationPlan(
        tool=MigrationTool.ALEMBIC,
        cwd=".",
        argv=live._TOOL_ARGV[MigrationTool.ALEMBIC],
        sql_files=(),
        runs_repo_code=True,
        reads=("alembic/versions/001_custom.py",),
    )
    _write_capture(
        authoring,
        source,
        plan=plan,
        sql_text="CREATE TABLE public.items (id integer PRIMARY KEY);\n",
    )
    contract = {
        "modality": "chat",
        "data_store": {"kind": "postgres"},
        "tools": [{"name": "get_item", "args": ["id"]}],
    }

    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_LIVE_SCHEMA", raising=False)
    assert live.captured(authoring, source) == []
    with pytest.raises(
        AlembicSchemaUnsupported, match="^source_schema_alembic_unsupported:"
    ):
        _adopted_seed_sql(authoring, source=source, contract=contract)
    with pytest.raises(
        AlembicSchemaUnsupported, match="^source_schema_alembic_unsupported:"
    ):
        _generic_postgres_seed_artifacts(
            authoring, staging, source=source, contract=contract, prefix=""
        )
