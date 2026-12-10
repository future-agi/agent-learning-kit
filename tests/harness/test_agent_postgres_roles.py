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
