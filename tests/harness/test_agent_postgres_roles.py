"""Sealed world Postgres creates agent-referenced NOLOGIN roles with read grants."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fi.alk.harness import process_runtime


def test_agent_postgres_roles_collects_sql_and_code_roles(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "db").mkdir(parents=True)
    (bundle_dir / "agent").mkdir(parents=True)
    (bundle_dir / "db" / "00_schema.sql").write_text(
        "CREATE TABLE orders (id INT);\nGRANT SELECT ON ALL TABLES IN SCHEMA public TO analyst_ro;\n",
        encoding="utf-8",
    )
    (bundle_dir / "agent" / "graph.py").write_text(
        "SQL = 'SET LOCAL ROLE analyst_ro; SELECT 1'\nIGNORED = 'SET ROLE postgres'\n",
        encoding="utf-8",
    )
    store = SimpleNamespace(
        migrations=("db/00_schema.sql",),
        seed_files=(),
    )

    assert process_runtime._agent_postgres_roles(bundle_dir, store) == ["analyst_ro"]


def test_ensure_agent_postgres_roles_creates_nologin_and_grants_non_alk_tables(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "db").mkdir(parents=True)
    (bundle_dir / "db" / "00_schema.sql").write_text(
        "GRANT USAGE ON SCHEMA public TO analyst_ro;\n",
        encoding="utf-8",
    )
    store = SimpleNamespace(
        migrations=("db/00_schema.sql",),
        seed_files=(),
    )

    executed: list[str] = []

    def fake_runner(*args, **kwargs):
        sql = kwargs.get("statement") or kwargs.get("sql") or (args[1] if len(args) > 1 else "")
        executed.append(str(sql))
        return ""

    process_runtime._ensure_agent_postgres_roles(
        port=5432,
        credentials=SimpleNamespace(username="admin", password="pw"),
        baseline_db="world",
        bundle_dir=bundle_dir,
        store=store,
        sql_runner=fake_runner,
        process_name="postgres",
    )

    statements = "\n".join(executed)
    assert 'CREATE ROLE "analyst_ro" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION' in statements
    assert f"IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{process_runtime.WORLD_ROLE_GROUP}') THEN GRANT \"analyst_ro\" TO \"{process_runtime.WORLD_ROLE_GROUP}\"" in statements
    assert "GRANT USAGE ON SCHEMA %I TO %I" in statements
    assert "GRANT SELECT ON TABLE %I.%I TO %I" in statements
    assert "\\_alk\\_%" in statements
    # Grants must sit inside the IF NOT EXISTS block so existing roles keep their own grants.
    not_exists_pos = statements.index("IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'analyst_ro')")
    grant_pos = statements.index("GRANT SELECT ON TABLE %I.%I TO %I")
    end_if_pos = statements.index("END IF;", grant_pos)
    assert not_exists_pos < grant_pos < end_if_pos


def test_agent_postgres_roles_ignores_python_comments_and_prose(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "agent").mkdir(parents=True)
    (bundle_dir / "agent" / "graph.py").write_text(
        '"""Set role for the current session."""\n'
        "# set role for the current session\n"
        "# SET LOCAL ROLE reporting_ro\n"
        "QUERY = 'SET LOCAL ROLE real_reader; SELECT 1'\n",
        encoding="utf-8",
    )
    store = SimpleNamespace(migrations=(), seed_files=())
    assert process_runtime._agent_postgres_roles(bundle_dir, store) == ["real_reader"]


def test_without_safe_create_roles_strips_nologin_agent_role_and_keeps_privileged(
    tmp_path: Path,
) -> None:
    sql_path = tmp_path / "source-schema.sql"
    sql_path.write_text(
        "CREATE TABLE orders (id INT);\n"
        "CREATE ROLE analyst_ro NOLOGIN;\n"
        'CREATE ROLE "reader_two";\n'
        "CREATE ROLE evil SUPERUSER;\n"
        "CREATE ROLE evil_login LOGIN;\n"
        "CREATE ROLE _alk_door_1 NOLOGIN;\n"
        "GRANT SELECT ON orders TO analyst_ro;\n",
        encoding="utf-8",
    )

    out_path, skipped = process_runtime._without_safe_create_roles(sql_path)
    assert skipped == 2
    rendered = out_path.read_text(encoding="utf-8")
    assert "-- left out by the harness (agent role): CREATE ROLE analyst_ro NOLOGIN;" in rendered
    assert '-- left out by the harness (agent role): CREATE ROLE "reader_two";' in rendered
    assert "CREATE ROLE evil SUPERUSER;" in rendered
    assert "CREATE ROLE evil_login LOGIN;" in rendered
    assert "CREATE ROLE _alk_door_1 NOLOGIN;" in rendered
    assert "GRANT SELECT ON orders TO analyst_ro;" in rendered


def test_seed_store_safely_precreates_safe_agent_role_and_strips_create_role_in_source_schema(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from fi.alk.harness.process_runtime import ManagedEngine

    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "seed").mkdir(parents=True)
    (bundle_dir / "seed" / "source-schema.sql").write_text(
        "CREATE TABLE orders (id INT);\n"
        "CREATE ROLE analyst_ro NOLOGIN;\n"
        "GRANT USAGE ON SCHEMA public TO analyst_ro;\n"
        "GRANT SELECT ON orders TO analyst_ro;\n",
        encoding="utf-8",
    )
    store = SimpleNamespace(
        migrations=("seed/source-schema.sql",),
        seed_files=(),
        database="world",
        user="world_user",
    )

    sql_calls: list[str] = []
    ran_as_login: list[str] = []

    def fake_sql(*args, **kwargs):
        stmt = kwargs.get("statement") or kwargs.get("sql") or (args[1] if len(args) > 1 else "")
        sql_calls.append(str(stmt))
        return ""

    monkeypatch.setattr(
        process_runtime,
        "store_login",
        lambda *a, **kw: SimpleNamespace(username="login_user", password="pw"),
    )
    monkeypatch.setattr(process_runtime, "_end_sessions_of", lambda *a, **kw: None)
    monkeypatch.setattr(process_runtime, "_adopt_harness_tables", lambda *a, **kw: None)
    monkeypatch.setattr(process_runtime, "_settle_harness_rows", lambda *a, **kw: None)
    monkeypatch.setattr(process_runtime, "seed_escalation_snapshot", lambda *a, **kw: set())
    monkeypatch.setattr(process_runtime, "_refuse_seed_escalation", lambda *a, **kw: None)
    monkeypatch.setattr(
        process_runtime,
        "_run_sql_as_login",
        lambda file, **kw: ran_as_login.append(Path(file).read_text(encoding="utf-8")),
    )

    process_runtime.seed_store_safely(
        store,
        engine=ManagedEngine.POSTGRES,
        bundle_dir=bundle_dir,
        port=5432,
        credentials=SimpleNamespace(username="admin", password="pw"),
        dbname="world",
        sql_runner=fake_sql,
        process_name="world-db",
        sync_run=lambda *a, **kw: None,
        user=None,
        group=None,
        rabbitmq_import=lambda *a, **kw: None,
        source_digest="",
        generic_artifact_root=None,
    )

    assert len(ran_as_login) == 1
    assert "-- left out by the harness (agent role): CREATE ROLE analyst_ro NOLOGIN;" in ran_as_login[0]
    assert "GRANT SELECT ON orders TO analyst_ro;" in ran_as_login[0]
    assert any(
        'CREATE ROLE "analyst_ro" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION'
        in stmt
        for stmt in sql_calls
    )
    # Explicit SQL grants in source-schema.sql mean post-seed does not overwrite with ALL TABLES grants.
    assert not any("GRANT SELECT ON TABLE %I.%I TO %I" in stmt for stmt in sql_calls)
