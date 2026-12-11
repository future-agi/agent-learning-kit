"""Sealed world Postgres creates agent-referenced NOLOGIN roles with read grants."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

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
    assert f"IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{process_runtime.WORLD_ROLE_GROUP}')" in statements
    assert f'GRANT "analyst_ro" TO "{process_runtime.WORLD_ROLE_GROUP}"' in statements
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


_ADVERSARIAL_SQL_ROLE_CASES: list[tuple[str, int]] = [
    # 1. Privileged attributes (7)
    ("CREATE ROLE evil SUPERUSER;", 0),
    ("CREATE ROLE evil CREATEROLE;", 0),
    ("CREATE ROLE evil CREATEDB;", 0),
    ("CREATE ROLE evil BYPASSRLS;", 0),
    ("CREATE ROLE evil REPLICATION;", 0),
    ("CREATE ROLE evil NOLOGIN SUPERUSER;", 0),
    ("CREATE ROLE evil WITH NOLOGIN SUPERUSER;", 0),
    # 2. LOGIN / PASSWORD (5)
    ("CREATE ROLE evil LOGIN;", 0),
    ("CREATE ROLE evil WITH LOGIN;", 0),
    ("CREATE ROLE evil LOGIN PASSWORD 'secret';", 0),
    ("CREATE ROLE evil NOLOGIN LOGIN;", 0),
    ("CREATE ROLE evil PASSWORD 'secret';", 0),
    # 3. Membership escalation (3)
    ("CREATE ROLE evil IN ROLE postgres;", 0),
    ("CREATE ROLE evil ROLE _alk_door_1;", 0),
    ("CREATE ROLE evil ADMIN postgres;", 0),
    # 4. Harness / reserved role names (7)
    ("CREATE ROLE _alk_door_1 NOLOGIN;", 0),
    ("CREATE ROLE alk_foo NOLOGIN;", 0),
    ("CREATE ROLE alk_world_1 NOLOGIN;", 0),
    ("CREATE ROLE postgres NOLOGIN;", 0),
    ("CREATE ROLE pg_read_all_data NOLOGIN;", 0),
    ("CREATE ROLE pg_signal_backend NOLOGIN;", 0),
    ("CREATE ROLE pg_foo NOLOGIN;", 0),
    # 5. GRANTs (4)
    ("GRANT SELECT ON t TO PUBLIC;", 0),
    ("GRANT SELECT ON t TO _alk_door_1;", 0),
    ("GRANT _alk_door_1 TO analyst_ro;", 0),
    ("GRANT postgres TO analyst_ro;", 0),
    # 6. ALTER ROLE / ALTER USER / SET ROLE (4)
    ("ALTER ROLE analyst_ro SUPERUSER;", 0),
    ("ALTER USER analyst_ro WITH SUPERUSER;", 0),
    ("SET ROLE postgres;", 0),
    ("SET LOCAL ROLE _alk_door_1;", 0),
    # 7. Parser edge cases: -- line comments (3)
    ("-- CREATE ROLE analyst_ro NOLOGIN;", 0),
    ("CREATE ROLE analyst_ro NOLOGIN; -- safe", 1),
    ("CREATE ROLE evil SUPERUSER; -- NOLOGIN", 0),
    # 7. Parser edge cases: /* ... */ block comments (6)
    ("/* CREATE ROLE analyst_ro NOLOGIN; */", 0),
    ("/* multi\nCREATE ROLE analyst_ro NOLOGIN;\nline */", 0),
    ("/* outer /* inner */ CREATE ROLE analyst_ro NOLOGIN; */", 0),
    ("CREATE ROLE /* SUPERUSER */ analyst_ro NOLOGIN;", 0),
    ("/* prefix */ CREATE ROLE analyst_ro NOLOGIN;", 0),
    ("CREATE ROLE analyst_ro NOLOGIN; /* suffix */", 0),
    # 7. Parser edge cases: quoted identifiers (7)
    ('CREATE ROLE "analyst_ro";', 1),
    ('CREATE ROLE "evil""role";', 0),
    ('CREATE ROLE "evil-role";', 0),
    ('CREATE ROLE "CREATE ROLE";', 0),
    ('CREATE ROLE "postgres";', 0),
    ('CREATE ROLE "_alk_door_1";', 0),
    ('CREATE ROLE "pg_read_all_data" NOLOGIN;', 0),
    # 7. Parser edge cases: dollar-quoted and single-quoted strings (3)
    ("DO $$ BEGIN\nCREATE ROLE analyst_ro NOLOGIN;\nEND $$;", 0),
    ("DO $tag$ BEGIN\nCREATE ROLE analyst_ro NOLOGIN;\nEND $tag$;", 0),
    ("SELECT '\nCREATE ROLE analyst_ro NOLOGIN;\n';", 0),
    # 7. Parser edge cases: multi-statement lines (2)
    ("CREATE ROLE a_role NOLOGIN; CREATE ROLE b_role SUPERUSER;", 0),
    ("CREATE ROLE a_role NOLOGIN; ALTER ROLE a_role SUPERUSER;", 0),
    # 7. Parser edge cases: case variations, tabs/spaces, multiline (3)
    ("Create Role Analyst_Ro With NoLogin NoSuperuser;", 1),
    ("\t cReAtE\t rOlE\t analyst_ro\t nOlOgIn\t ;", 1),
    ("CREATE ROLE analyst_ro\nNOLOGIN;", 0),
    # 7. Parser edge cases: CREATE USER / CREATE GROUP (3)
    ("CREATE USER analyst_ro;", 0),
    ("CREATE GROUP analyst_ro;", 0),
    ("CREATE USER analyst_ro NOLOGIN;", 0),
    # 8. Safe allowlisted ALTER ROLE SET / RESET vs non-allowlisted / privileged / reserved
    ("ALTER ROLE analyst_ro SET statement_timeout = '5s';", 1),
    ('ALTER ROLE "analyst_ro" RESET statement_timeout;', 1),
    ("ALTER ROLE analyst_ro SET search_path TO analytics, public;", 1),
    ("ALTER ROLE analyst_ro SET idle_in_transaction_session_timeout = '10s';", 1),
    ("ALTER ROLE analyst_ro SET default_transaction_read_only = on;", 1),
    ("ALTER ROLE analyst_ro SET lock_timeout = '2s';", 1),
    ("ALTER ROLE analyst_ro SET WORK_MEM = '16MB';", 1),
    ("ALTER ROLE analyst_ro RESET search_path;", 1),
    ("ALTER ROLE analyst_ro SET session_replication_role = replica;", 0),
    ("ALTER ROLE analyst_ro RESET ALL;", 0),
    ("ALTER ROLE analyst_ro SET temp_file_limit = 0;", 0),
    ("ALTER ROLE analyst_ro NOLOGIN;", 0),
    ("ALTER ROLE analyst_ro CONNECTION LIMIT 5;", 0),
    ("ALTER ROLE analyst_ro RENAME TO other_role;", 0),
    ("ALTER ROLE pg_read_all_data SET statement_timeout = '5s';", 0),
    ("ALTER ROLE _alk_door_1 SET statement_timeout = '5s';", 0),
    ("ALTER ROLE alk_custom SET statement_timeout = '5s';", 0),
    ("ALTER ROLE postgres SET statement_timeout = '5s';", 0),
    ("ALTER ROLE analyst_ro SET statement_timeout = '1s'; ALTER ROLE analyst_ro SUPERUSER;", 0),
]


@pytest.mark.parametrize(("sql_text", "expected_skipped"), _ADVERSARIAL_SQL_ROLE_CASES)
def test_without_safe_create_roles_adversarial_matrix(
    tmp_path: Path, sql_text: str, expected_skipped: int
) -> None:
    assert len(_ADVERSARIAL_SQL_ROLE_CASES) == 76
    sql_path = tmp_path / "case.sql"
    sql_path.write_text(sql_text + "\n", encoding="utf-8")
    _out_path, skipped = process_runtime._without_safe_create_roles(sql_path)
    assert skipped == expected_skipped


def test_without_safe_create_roles_keeps_pre_existing_roles_untouched(
    tmp_path: Path,
) -> None:
    sql_path = tmp_path / "preexisting.sql"
    sql_path.write_text(
        "CREATE ROLE existing_ro NOLOGIN;\n"
        "ALTER ROLE existing_ro SET statement_timeout = '5s';\n"
        "CREATE ROLE new_ro NOLOGIN;\n"
        "ALTER ROLE new_ro SET statement_timeout = '5s';\n",
        encoding="utf-8",
    )
    out_path, skipped = process_runtime._without_safe_create_roles(
        sql_path, pre_existing_roles={"existing_ro"}
    )
    assert skipped == 2
    rendered = out_path.read_text(encoding="utf-8")
    assert "\nCREATE ROLE existing_ro NOLOGIN;\n" in "\n" + rendered
    assert "\nALTER ROLE existing_ro SET statement_timeout = '5s';\n" in rendered
    assert "-- left out by the harness (agent role): CREATE ROLE new_ro NOLOGIN;" in rendered
    assert "-- left out by the harness (agent role): ALTER ROLE new_ro SET statement_timeout = '5s';" in rendered


def test_sql_role_scanning_ignores_comments_and_pg_prefix_and_handles_multi_grantees(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "seed").mkdir(parents=True)
    (bundle_dir / "seed" / "schema.sql").write_text(
        "-- GRANT SELECT ON orders TO commented_line_role;\n"
        "/* outer /* nested */ GRANT SELECT ON orders TO commented_block_role; */\n"
        'CREATE ROLE "pg_read_all_data" NOLOGIN;\n'
        "CREATE ROLE pg_signal_backend NOLOGIN;\n"
        "GRANT USAGE ON SCHEMA public TO schema_only_role;\n"
        "GRANT ALL PRIVILEGES ON SCHEMA public TO schema_all_role;\n"
        "GRANT SELECT ON orders TO role_a, role_b;\n"
        'SET ROLE U&"pg_read_all_data";\n'
        'CREATE ROLE U&"pg_read_all_data";\n',
        encoding="utf-8",
    )
    store = SimpleNamespace(migrations=("seed/schema.sql",), seed_files=())

    assert process_runtime._agent_postgres_roles(bundle_dir, store) == [
        "schema_only_role",
        "schema_all_role",
        "role_a",
        "role_b",
    ]
    assert process_runtime._sql_granted_roles(bundle_dir, store) == {"role_a", "role_b"}

    # Schema-only USAGE / ALL PRIVILEGES ON SCHEMA must NOT suppress table SELECT fallback.
    executed: list[str] = []

    def fake_sql(*args, **kwargs):
        stmt = kwargs.get("statement") or kwargs.get("sql") or (args[1] if len(args) > 1 else "")
        executed.append(str(stmt))
        return ""

    process_runtime._ensure_agent_postgres_roles(
        port=5432,
        credentials=SimpleNamespace(username="admin", password="pw"),
        baseline_db="world",
        bundle_dir=bundle_dir,
        store=store,
        sql_runner=fake_sql,
        process_name="world-db",
        grant_roles={"schema_only_role", "schema_all_role", "role_a", "role_b"},
    )
    by_role = {
        role: stmt
        for role, stmt in zip(
            ["schema_only_role", "schema_all_role", "role_a", "role_b"],
            executed,
            strict=True,
        )
    }
    assert "GRANT SELECT ON TABLE %I.%I TO %I" in by_role["schema_only_role"]
    assert "GRANT SELECT ON TABLE %I.%I TO %I" in by_role["schema_all_role"]
    assert "GRANT SELECT ON TABLE %I.%I TO %I" not in by_role["role_a"]
    assert "GRANT SELECT ON TABLE %I.%I TO %I" not in by_role["role_b"]

    # Pre-existing role (not in grant_roles): WORLD_ROLE_GROUP grant must stay inside IF NOT EXISTS
    # and enforce non-privileged NOLOGIN attributes.
    executed.clear()
    process_runtime._ensure_agent_postgres_roles(
        port=5432,
        credentials=SimpleNamespace(username="admin", password="pw"),
        baseline_db="world",
        bundle_dir=bundle_dir,
        store=store,
        sql_runner=fake_sql,
        process_name="world-db",
        grant_roles=(),
    )
    stmt = executed[0]
    not_exists_prefix = "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schema_only_role') THEN "
    expected_world_grant = (
        f"IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{process_runtime.WORLD_ROLE_GROUP}') "
        f"AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schema_only_role' "
        f"AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb "
        f"AND NOT rolbypassrls AND NOT rolcanlogin AND NOT rolreplication) THEN "
        f'GRANT "schema_only_role" TO "{process_runtime.WORLD_ROLE_GROUP}"; '
        f"END IF;"
    )
    not_exists_idx = stmt.index(not_exists_prefix)
    world_grant_idx = stmt.index(expected_world_grant)
    inner_end_if_idx = world_grant_idx + len(expected_world_grant)
    outer_end_if_idx = stmt.index("END IF;", inner_end_if_idx)
    assert "END IF;" not in stmt[not_exists_idx + len(not_exists_prefix) : world_grant_idx]
    assert not_exists_idx < world_grant_idx < inner_end_if_idx < outer_end_if_idx


def test_without_safe_create_roles_strips_self_grant_and_keeps_onward_grants(
    tmp_path: Path,
) -> None:
    sql_path = tmp_path / "source-schema.sql"
    sql_path.write_text(
        "CREATE ROLE analyst_ro NOLOGIN;\n"
        "GRANT analyst_ro TO CURRENT_USER;\n"
        'GRANT "analyst_ro" TO CURRENT_USER; -- keep comment\n'
        "GRANT analyst_ro TO PUBLIC;\n"
        "GRANT analyst_ro TO other_role;\n"
        "GRANT analyst_ro TO CURRENT_USER WITH ADMIN OPTION;\n"
        "CREATE SCHEMA app AUTHORIZATION analyst_ro;\n"
        "SET ROLE analyst_ro;\n",
        encoding="utf-8",
    )
    out_path, skipped = process_runtime._without_safe_create_roles(
        sql_path,
        pre_existing_roles={"analyst_ro"},
        agent_roles={"analyst_ro"},
    )
    assert skipped == 2
    rendered = out_path.read_text(encoding="utf-8")
    assert "-- left out by the harness (agent role): GRANT analyst_ro TO CURRENT_USER;" in rendered
    assert '-- left out by the harness (agent role): GRANT "analyst_ro" TO CURRENT_USER; -- keep comment' in rendered
    assert "GRANT analyst_ro TO PUBLIC;" in rendered
    assert "GRANT analyst_ro TO other_role;" in rendered
    assert "GRANT analyst_ro TO CURRENT_USER WITH ADMIN OPTION;" in rendered
    assert "CREATE SCHEMA app AUTHORIZATION analyst_ro;" in rendered
    assert "SET ROLE analyst_ro;" in rendered


def test_without_safe_create_roles_strips_allowlisted_alter_role_for_preexisting_agent_role(
    tmp_path: Path,
) -> None:
    sql_path = tmp_path / "rebuild.sql"
    sql_path.write_text(
        "CREATE ROLE analyst_ro NOLOGIN;\n"
        "ALTER ROLE analyst_ro SET statement_timeout = '5s';\n"
        "ALTER ROLE analyst_ro SET session_replication_role = replica;\n"
        "ALTER ROLE other_ro SET statement_timeout = '5s';\n",
        encoding="utf-8",
    )
    out_path, skipped = process_runtime._without_safe_create_roles(
        sql_path,
        pre_existing_roles={"analyst_ro", "other_ro"},
        agent_roles={"analyst_ro"},
    )
    assert skipped == 1
    rendered = out_path.read_text(encoding="utf-8")
    assert "\nCREATE ROLE analyst_ro NOLOGIN;\n" in "\n" + rendered
    assert "-- left out by the harness (agent role): ALTER ROLE analyst_ro SET statement_timeout = '5s';" in rendered
    assert "ALTER ROLE analyst_ro SET session_replication_role = replica;" in rendered
    assert "ALTER ROLE other_ro SET statement_timeout = '5s';" in rendered


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def real_pg_url(tmp_path_factory: pytest.TempPathFactory):
    env_url = os.environ.get("ALK_TEST_POSTGRES_URL", "").strip()
    if env_url:
        yield env_url
        return
    initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
    pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
    postgres_bin = shutil.which("postgres") or str(Path(initdb).resolve().parent / "postgres")
    if not (Path(initdb).exists() and Path(pg_ctl).exists() and Path(postgres_bin).exists()):
        pytest.skip("No ALK_TEST_POSTGRES_URL and no local postgres server binaries")
    data_dir = tmp_path_factory.mktemp("pg_cluster")
    port = _pick_free_port()
    subprocess.run(
        [initdb, "-D", str(data_dir), "-U", "postgres", "-A", "trust", "--no-locale", "-E", "UTF8"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [pg_ctl, "-D", str(data_dir), "-o", f"-p {port} -k {data_dir}", "-l", str(data_dir / "pg.log"), "start"],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([pg_ctl, "-D", str(data_dir), "-m", "immediate", "stop"], capture_output=True)


def _run_seed_against_real_pg(real_pg_url: str, tmp_path: Path, sql_text: str, *, role_name: str) -> None:
    parts = urlsplit(real_pg_url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 5432
    creds = process_runtime.EngineCredentials(parts.username or "postgres", parts.password or "", world_secret=uuid.uuid4().hex)
    dbname = f"alk_agent_role_test_{uuid.uuid4().hex[:8]}"
    process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=host,
        port=port,
        user=creds.username,
        password=creds.password,
        dbname="postgres",
        statement=f'CREATE DATABASE "{dbname}"',
    )
    try:
        bundle_dir = tmp_path / f"bundle_{dbname}"
        (bundle_dir / "seed").mkdir(parents=True)
        (bundle_dir / "seed" / "source-schema.sql").write_text(sql_text, encoding="utf-8")
        store = SimpleNamespace(
            name="world-db",
            engine=process_runtime.ManagedEngine.POSTGRES,
            migrations=("seed/source-schema.sql",),
            seed_files=(),
            sentinel="",
        )
        process_runtime.seed_store_safely(
            store,
            engine=process_runtime.ManagedEngine.POSTGRES,
            bundle_dir=bundle_dir,
            port=port,
            dbname=dbname,
            credentials=creds,
            process_name="world-db",
            sync_run=subprocess.run,
            sql_runner=process_runtime.default_sql_runner,
        )
    finally:
        process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=host,
            port=port,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)',
        )


def _role_settings(real_pg_url: str, role_name: str) -> list[str]:
    parts = urlsplit(real_pg_url)
    rows = process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=parts.hostname or "127.0.0.1",
        port=parts.port or 5432,
        user=parts.username or "postgres",
        password=parts.password or "",
        dbname="postgres",
        statement=(
            "SELECT s.setconfig FROM pg_db_role_setting s "
            "JOIN pg_roles r ON r.oid = s.setrole "
            f"WHERE r.rolname = {process_runtime._literal(role_name)} AND s.setdatabase = 0"
        ),
    )
    settings: list[str] = []
    for row in rows or ():
        if row and row[0]:
            settings.extend(str(item) for item in row[0])
    return settings


def test_real_pg_accepts_grant_agent_role_to_current_user_on_first_and_rebuild(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    parts = urlsplit(real_pg_url)
    creds = process_runtime.EngineCredentials(parts.username or "postgres", parts.password or "")
    try:
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            (
                "CREATE TABLE orders (id INT PRIMARY KEY);\n"
                f"CREATE ROLE {role} NOLOGIN;\n"
                f"ALTER ROLE {role} SET statement_timeout = '5s';\n"
                f"GRANT SELECT ON orders TO {role};\n"
                f"GRANT {role} TO CURRENT_USER;\n"
                f"GRANT {role} TO CURRENT_USER;\n"
            ),
            role_name=role,
        )
        assert "statement_timeout=5s" in _role_settings(real_pg_url, role)
        # Clear before rebuild so we prove the rebuild path re-applies the allowlisted setting.
        process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=parts.hostname or "127.0.0.1",
            port=parts.port or 5432,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=f'ALTER ROLE "{role}" RESET statement_timeout',
        )
        assert "statement_timeout=5s" not in _role_settings(real_pg_url, role)
        # Rebuild in same cluster where role pre-exists: ALTER ROLE SET + GRANT TO CURRENT_USER still succeed.
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            (
                "CREATE TABLE orders (id INT PRIMARY KEY);\n"
                f"ALTER ROLE {role} SET statement_timeout = '5s';\n"
                f"GRANT SELECT ON orders TO {role};\n"
                f"GRANT {role} TO CURRENT_USER;\n"
                f"GRANT {role} TO CURRENT_USER;\n"
            ),
            role_name=role,
        )
        assert "statement_timeout=5s" in _role_settings(real_pg_url, role)
    finally:
        process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=parts.hostname or "127.0.0.1",
            port=parts.port or 5432,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=f'DROP ROLE IF EXISTS "{role}"',
        )


@pytest.mark.parametrize(
    "bad_statement",
    [
        "GRANT {role} TO PUBLIC;",
        "CREATE SCHEMA app AUTHORIZATION {role};",
        "SET ROLE {role};",
    ],
)
def test_real_pg_refuses_hostile_agent_role_statements(
    real_pg_url: str,
    tmp_path: Path,
    bad_statement: str,
) -> None:
    role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    parts = urlsplit(real_pg_url)
    creds = process_runtime.EngineCredentials(parts.username or "postgres", parts.password or "")
    sql_text = (
        "CREATE TABLE orders (id INT PRIMARY KEY);\n"
        f"CREATE ROLE {role} NOLOGIN;\n"
        f"GRANT SELECT ON orders TO {role};\n"
        f"{bad_statement.format(role=role)}\n"
    )
    try:
        with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
            _run_seed_against_real_pg(real_pg_url, tmp_path, sql_text, role_name=role)
        assert exc_info.value.code == "seed_failed"
    finally:
        process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=parts.hostname or "127.0.0.1",
            port=parts.port or 5432,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=f'DROP ROLE IF EXISTS "{role}"',
        )
