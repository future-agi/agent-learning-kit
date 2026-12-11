"""Sealed world Postgres creates bundle-declared NOLOGIN roles and classifies role statements structurally."""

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

from fi.alk.harness import bundle_sql, process_runtime


def test_agent_postgres_roles_collects_only_declared_create_roles_from_store_sql(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "db").mkdir(parents=True)
    (bundle_dir / "agent").mkdir(parents=True)
    (bundle_dir / "db" / "00_schema.sql").write_text(
        "CREATE TABLE orders (id INT);\n"
        "CREATE ROLE analyst_ro NOLOGIN;\n"
        'CREATE ROLE "MixedCase" WITH NOLOGIN NOSUPERUSER;\n'
        "CREATE ROLE evil_login LOGIN;\n"
        "CREATE ROLE all NOLOGIN;\n"
        "CREATE ROLE world_reader NOLOGIN;\n"
        'CREATE ROLE U&"\\0061ll" NOLOGIN;\n'
        "GRANT SELECT ON ALL TABLES IN SCHEMA public TO grantee_only_role;\n",
        encoding="utf-8",
    )
    (bundle_dir / "agent" / "graph.py").write_text(
        "SQL = 'SET LOCAL ROLE code_only_role; SELECT 1'\n"
        "IGNORED = 'SET ROLE postgres'\n",
        encoding="utf-8",
    )
    store = SimpleNamespace(
        migrations=("db/00_schema.sql",),
        seed_files=(),
    )

    assert process_runtime._agent_postgres_roles(bundle_dir, store) == [
        "analyst_ro",
        "MixedCase",
    ]


def test_ensure_agent_postgres_roles_creates_nologin_and_grants_non_alk_tables(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "db").mkdir(parents=True)
    (bundle_dir / "db" / "00_schema.sql").write_text(
        'CREATE ROLE "Analyst_Ro" NOLOGIN;\n'
        'GRANT USAGE ON SCHEMA public TO "Analyst_Ro";\n',
        encoding="utf-8",
    )
    store = SimpleNamespace(
        migrations=("db/00_schema.sql",),
        seed_files=(),
    )

    executed: list[str] = []

    def fake_runner(*args, **kwargs):
        sql_text = kwargs.get("statement") or kwargs.get("sql") or (args[1] if len(args) > 1 else "")
        executed.append(str(sql_text))
        return ""

    # create_only=True must NOT grant to WORLD_ROLE_GROUP (that happens only post-escalation check).
    created = process_runtime._ensure_agent_postgres_roles(
        port=5432,
        credentials=SimpleNamespace(username="admin", password="pw"),
        baseline_db="world",
        bundle_dir=bundle_dir,
        store=store,
        sql_runner=fake_runner,
        process_name="postgres",
        create_only=True,
    )
    assert created == {"Analyst_Ro"}
    pre_statements = "\n".join(executed)
    assert 'CREATE ROLE "Analyst_Ro" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION' in pre_statements
    assert f'GRANT "Analyst_Ro" TO "{process_runtime.WORLD_ROLE_GROUP}"' not in pre_statements

    executed.clear()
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
    assert 'CREATE ROLE "Analyst_Ro" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION' in statements
    assert f"IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{process_runtime.WORLD_ROLE_GROUP}')" in statements
    assert f'GRANT "Analyst_Ro" TO "{process_runtime.WORLD_ROLE_GROUP}"' in statements
    assert "GRANT USAGE ON SCHEMA %I TO %I" in statements
    assert "GRANT SELECT ON TABLE %I.%I TO %I" in statements
    assert "\\_alk\\_%" in statements


def test_ensure_agent_postgres_roles_refuses_preexisting_privileged_or_login_role(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "db").mkdir(parents=True)
    (bundle_dir / "db" / "00_schema.sql").write_text(
        "CREATE ROLE analyst_ro NOLOGIN;\n",
        encoding="utf-8",
    )
    store = SimpleNamespace(migrations=("db/00_schema.sql",), seed_files=())

    def fake_runner(*args, **kwargs):
        return [("analyst_ro", True)]

    with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
        process_runtime._ensure_agent_postgres_roles(
            port=5432,
            credentials=SimpleNamespace(username="admin", password="pw"),
            baseline_db="world",
            bundle_dir=bundle_dir,
            store=store,
            sql_runner=fake_runner,
            process_name="postgres",
            create_only=True,
        )
    assert exc_info.value.code == "seed_failed"


def test_sql_role_scanning_ignores_comments_and_handles_multi_grantees(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "seed").mkdir(parents=True)
    (bundle_dir / "seed" / "schema.sql").write_text(
        "-- CREATE ROLE commented_line_role NOLOGIN;\n"
        "/* outer /* nested */ CREATE ROLE commented_block_role NOLOGIN; */\n"
        "CREATE ROLE schema_only_role NOLOGIN;\n"
        "CREATE ROLE schema_all_role NOLOGIN;\n"
        "CREATE ROLE role_a NOLOGIN;\n"
        "CREATE ROLE role_b NOLOGIN;\n"
        "GRANT USAGE ON SCHEMA public TO schema_only_role;\n"
        "GRANT ALL PRIVILEGES ON SCHEMA public TO schema_all_role;\n"
        "GRANT SELECT ON orders TO role_a, role_b;\n",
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


_CLASSIFY_CASES: list[tuple[str, str | None]] = [
    # Safe CREATE ROLE
    ("CREATE ROLE analyst_ro NOLOGIN;", "create_role"),
    ("CREATE ROLE analyst_ro NOLOGIN; -- trailing comment", "create_role"),
    ('CREATE ROLE "MixedCase" WITH NOLOGIN NOSUPERUSER;', "create_role"),
    ("Create Role Analyst_Ro With NoLogin NoSuperuser;", "create_role"),
    ("\t cReAtE\t rOlE\t analyst_ro\t nOlOgIn\t ;", "create_role"),
    ("CREATE ROLE /* comment */ analyst_ro NOLOGIN;", "create_role"),
    ("CREATE ROLE analyst_ro\nNOLOGIN;", "create_role"),
    # Unsafe / forbidden CREATE ROLE -> None (goes to restricted login)
    ("CREATE ROLE evil SUPERUSER;", None),
    ("CREATE ROLE evil CREATEROLE;", None),
    ("CREATE ROLE evil CREATEDB;", None),
    ("CREATE ROLE evil BYPASSRLS;", None),
    ("CREATE ROLE evil REPLICATION;", None),
    ("CREATE ROLE evil LOGIN;", None),
    ("CREATE ROLE evil WITH LOGIN;", None),
    ("CREATE ROLE evil PASSWORD 'secret';", None),
    ("CREATE ROLE evil IN ROLE postgres;", None),
    ("CREATE ROLE evil ADMIN postgres;", None),
    ("CREATE ROLE _alk_door_1 NOLOGIN;", None),
    ("CREATE ROLE alk_foo NOLOGIN;", None),
    ("CREATE ROLE world_reader NOLOGIN;", None),
    ("CREATE ROLE all NOLOGIN;", None),
    ('CREATE ROLE "all" NOLOGIN;', None),
    ('CREATE ROLE U&"\\0061ll" NOLOGIN;', None),
    ("CREATE ROLE postgres NOLOGIN;", None),
    ("CREATE ROLE pg_read_all_data NOLOGIN;", None),
    ('CREATE ROLE "postgres";', None),
    ("CREATE USER analyst_ro NOLOGIN;", None),
    ("CREATE GROUP analyst_ro;", None),
    ("CREATE ROLE a_role NOLOGIN; CREATE ROLE b_role SUPERUSER;", None),
    # Safe GRANT <declared> TO CURRENT_USER
    ("GRANT analyst_ro TO CURRENT_USER;", "grant_self"),
    ('GRANT "MixedCase" TO CURRENT_USER; -- comment', "grant_self"),
    # Unsafe GRANTs -> None
    ("GRANT undeclared_ro TO CURRENT_USER;", None),
    ("GRANT analyst_ro TO CURRENT_USER WITH ADMIN OPTION;", None),
    ("GRANT analyst_ro TO CURRENT_USER WITH INHERIT FALSE;", None),
    ("GRANT analyst_ro TO CURRENT_USER GRANTED BY alk_migrator;", None),
    ("GRANT analyst_ro TO SESSION_USER;", None),
    ("GRANT analyst_ro TO CURRENT_ROLE;", None),
    ("GRANT analyst_ro TO alk_migrator;", None),
    ("GRANT analyst_ro TO PUBLIC;", None),
    ("GRANT analyst_ro TO other_role;", None),
    ("GRANT analyst_ro, other_role TO CURRENT_USER;", None),
    ('GRANT U&"analyst_ro" TO CURRENT_USER;', None),
    # Safe ALTER ROLE <declared> SET/RESET
    ("ALTER ROLE analyst_ro SET statement_timeout = '5s';", "alter_role"),
    ('ALTER ROLE "MixedCase" RESET statement_timeout;', "alter_role"),
    ("ALTER ROLE analyst_ro SET search_path TO analytics, public;", "alter_role"),
    ("ALTER ROLE analyst_ro SET idle_in_transaction_session_timeout = '10s';", "alter_role"),
    ("ALTER ROLE analyst_ro SET default_transaction_read_only = on;", "alter_role"),
    ("ALTER ROLE analyst_ro SET lock_timeout = '2s';", "alter_role"),
    ("ALTER ROLE analyst_ro SET WORK_MEM = '16MB';", "alter_role"),
    ("ALTER ROLE analyst_ro RESET search_path;", "alter_role"),
    # Unsafe ALTER ROLE -> None
    ("ALTER ROLE undeclared_ro SET statement_timeout = '5s';", None),
    ("ALTER ROLE all SET statement_timeout = '1ms';", None),
    ('ALTER ROLE "all" SET statement_timeout = \'1ms\';', None),
    ("ALTER ROLE world_reader SET statement_timeout = '1ms';", None),
    ("ALTER ROLE postgres SET statement_timeout = '5s';", None),
    ("ALTER ROLE analyst_ro SET session_replication_role = replica;", None),
    ("ALTER ROLE analyst_ro RESET ALL;", None),
    ("ALTER ROLE analyst_ro IN DATABASE postgres SET statement_timeout = '1ms';", None),
    ("ALTER ROLE analyst_ro SUPERUSER;", None),
    ("ALTER ROLE analyst_ro RENAME TO other_role;", None),
    ("ALTER ROLE analyst_ro SET statement_timeout = '5s'; DROP TABLE orders;", None),
]


@pytest.mark.parametrize(("sql_text", "expected_kind"), _CLASSIFY_CASES)
def test_classify_role_statement_matrix(sql_text: str, expected_kind: str | None) -> None:
    classified = bundle_sql.classify_role_statement(
        sql_text,
        declared_roles={"analyst_ro", "MixedCase"},
        is_forbidden_role=process_runtime._is_reserved_or_harness_pg_role,
    )
    assert (classified.kind if classified is not None else None) == expected_kind


def test_seed_store_safely_precreates_safe_agent_role_and_passes_declared_roles(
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
    passed_declared: list[set[str]] = []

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
        lambda file, **kw: passed_declared.append(set(kw.get("declared_roles", ()))),
    )

    process_runtime.seed_store_safely(
        store,
        engine=ManagedEngine.POSTGRES,
        bundle_dir=bundle_dir,
        port=5432,
        dbname="world",
        credentials=SimpleNamespace(username="admin", password="pw"),
        process_name="world-db",
        sql_runner=fake_sql,
        sync_run=lambda *a, **kw: None,
        user=None,
        group=None,
        rabbitmq_import=lambda *a, **kw: None,
        source_digest="",
        generic_artifact_root=None,
    )

    assert passed_declared == [{"analyst_ro"}]
    assert any(
        'CREATE ROLE "analyst_ro" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION'
        in stmt
        for stmt in sql_calls
    )
    assert not any("GRANT SELECT ON TABLE %I.%I TO %I" in stmt for stmt in sql_calls)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def real_pg_url(tmp_path_factory: pytest.TempPathFactory):
    env_url = (
        os.environ.get("ALK_TEST_POSTGRES_URL", "").strip()
        or os.environ.get("ALK_TEST_POSTGRES_DSN", "").strip()
    )
    if env_url:
        yield env_url
        return
    initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
    pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
    postgres_bin = shutil.which("postgres") or str(Path(initdb).resolve().parent / "postgres")
    if not (Path(initdb).exists() and Path(pg_ctl).exists() and Path(postgres_bin).exists()):
        pytest.skip("No ALK_TEST_POSTGRES_URL/DSN and no local postgres server binaries")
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


def _pg_creds(real_pg_url: str) -> tuple[str, int, process_runtime.EngineCredentials]:
    parts = urlsplit(real_pg_url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 5432
    creds = process_runtime.EngineCredentials(
        parts.username or "postgres", parts.password or "", world_secret=uuid.uuid4().hex
    )
    return host, port, creds


def _run_seed_against_real_pg(real_pg_url: str, tmp_path: Path, sql_text: str) -> None:
    host, port, creds = _pg_creds(real_pg_url)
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
    host, port, creds = _pg_creds(real_pg_url)
    rows = process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=host,
        port=port,
        user=creds.username,
        password=creds.password,
        dbname="postgres",
        statement=(
            "SELECT s.setconfig FROM pg_db_role_setting s "
            "JOIN pg_roles r ON r.oid = s.setrole "
            f"WHERE r.rolname = {process_runtime._literal(role_name)}"
        ),
    )
    settings: list[str] = []
    for row in rows or ():
        if row and row[0]:
            settings.extend(str(item) for item in row[0])
    return settings


def test_real_pg_data_analyst_seed_three_builds_and_warns_without_superuser_apply(
    real_pg_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    seed_sql = (
        "CREATE TABLE orders (id INT PRIMARY KEY);\n"
        f"CREATE ROLE {role} NOLOGIN;\n"
        f"ALTER ROLE {role} SET statement_timeout = '5s';\n"
        f"GRANT SELECT ON orders TO {role};\n"
        f"GRANT {role} TO CURRENT_USER;\n"
        f"GRANT {role} TO CURRENT_USER;\n"
    )
    try:
        with caplog.at_level("WARNING", logger=process_runtime.logger.name):
            for _ in range(3):
                _run_seed_against_real_pg(real_pg_url, tmp_path, seed_sql)
                assert "statement_timeout=5s" not in _role_settings(real_pg_url, role)
        assert "seed/source-schema.sql" in caplog.text
        assert "role settings never apply to a role used with SET ROLE; set it in the session" in caplog.text
        assert "the seed runs as its own login; the agent switches to the role at run time" in caplog.text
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
            statement=f'DROP ROLE IF EXISTS "{role}"',
        )


def test_real_pg_three_build_cluster_independence_with_world_group(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    role_a = f"analyst_a_{uuid.uuid4().hex[:6]}"
    role_c = f"analyst_c_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    world_group = process_runtime.WORLD_ROLE_GROUP
    created_group = False
    existing_group = process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=host,
        port=port,
        user=creds.username,
        password=creds.password,
        dbname="postgres",
        statement=f"SELECT 1 FROM pg_roles WHERE rolname = '{world_group}'",
    )
    if not existing_group:
        process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=host,
            port=port,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=f'CREATE ROLE "{world_group}" NOLOGIN',
        )
        created_group = True
    try:
        # Build 1: declares role_a -> granted to alk_world_tools post-check.
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE orders (id INT PRIMARY KEY);\nCREATE ROLE {role_a} NOLOGIN;\nGRANT SELECT ON orders TO {role_a};\n",
        )
        # Build 2: no agent roles -> _NORMALISE_MEMBERSHIPS revokes role_a from alk_world_tools, build succeeds.
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            "CREATE TABLE orders (id INT PRIMARY KEY);\n",
        )
        members = process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=host,
            port=port,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=(
                "SELECT g.rolname FROM pg_auth_members a "
                "JOIN pg_roles m ON m.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
                f"WHERE m.rolname = '{world_group}' AND g.rolname IN ('{role_a}', '{role_c}')"
            ),
        )
        assert not members
        # Build 3: declares role_c -> succeeds and only role_c is granted to alk_world_tools.
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE orders (id INT PRIMARY KEY);\nCREATE ROLE {role_c} NOLOGIN;\nGRANT SELECT ON orders TO {role_c};\n",
        )
        members_after = process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=host,
            port=port,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=(
                "SELECT g.rolname FROM pg_auth_members a "
                "JOIN pg_roles m ON m.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
                f"WHERE m.rolname = '{world_group}' AND g.rolname IN ('{role_a}', '{role_c}')"
            ),
        )
        assert [row[0] for row in members_after] == [role_c]
    finally:
        for stmt in (
            f'DROP ROLE IF EXISTS "{role_a}"',
            f'DROP ROLE IF EXISTS "{role_c}"',
            *(
                (f'DROP ROLE IF EXISTS "{world_group}"',)
                if created_group
                else ()
            ),
        ):
            process_runtime._call_sql(
                process_runtime.default_sql_runner,
                stage="baseline",
                process_name="world-db",
                host=host,
                port=port,
                user=creds.username,
                password=creds.password,
                dbname="postgres",
                statement=stmt,
            )


def test_real_pg_positive_anon_nologin_mixed_case_and_policy(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    mixed_role = f"Mixed_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    try:
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            (
                "CREATE TABLE orders (id INT PRIMARY KEY);\n"
                "CREATE ROLE anon NOLOGIN;\n"
                f'CREATE ROLE "{mixed_role}" NOLOGIN;\n'
                "GRANT SELECT ON orders TO anon;\n"
                f'GRANT SELECT ON orders TO "{mixed_role}";\n'
                f'CREATE POLICY p_mixed ON orders FOR SELECT TO "{mixed_role}" USING (true);\n'
            ),
        )
        rows = process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=host,
            port=port,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement=(
                "SELECT rolname, rolcanlogin FROM pg_roles "
                f"WHERE rolname IN ('anon', {process_runtime._literal(mixed_role)}) ORDER BY rolname"
            ),
        )
        assert ("anon", False) in rows
        assert (mixed_role, False) in rows
    finally:
        for rname in ("anon", mixed_role):
            process_runtime._call_sql(
                process_runtime.default_sql_runner,
                stage="baseline",
                process_name="world-db",
                host=host,
                port=port,
                user=creds.username,
                password=creds.password,
                dbname="postgres",
                statement=f'DROP ROLE IF EXISTS "{rname}"',
            )


def test_real_pg_role_text_inside_function_copy_and_scs_off(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    host, port, creds = _pg_creds(real_pg_url)
    # Function body & COPY data containing CREATE ROLE text must build cleanly without creating evil.
    _run_seed_against_real_pg(
        real_pg_url,
        tmp_path,
        (
            "CREATE TABLE notes (body text);\n"
            "CREATE FUNCTION f_note() RETURNS text LANGUAGE sql AS $$ SELECT 'CREATE ROLE evil_fn SUPERUSER;'; $$;\n"
            "COPY notes (body) FROM stdin;\n"
            "CREATE ROLE evil_copy SUPERUSER;\n"
            "\\.\n"
        ),
    )
    evil_rows = process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=host,
        port=port,
        user=creds.username,
        password=creds.password,
        dbname="postgres",
        statement="SELECT rolname FROM pg_roles WHERE rolname IN ('evil_fn', 'evil_copy')",
    )
    assert not evil_rows

    # standard_conforming_strings turned off part-way through: 'a\\' ends the string so CREATE ROLE is refused.
    with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            (
                "SET standard_conforming_strings = off;\n"
                "SELECT 'a\\\\';\n"
                "CREATE ROLE evil_scs SUPERUSER;\n"
            ),
        )
    assert exc_info.value.code == "seed_failed"
    evil_scs_rows = process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=host,
        port=port,
        user=creds.username,
        password=creds.password,
        dbname="postgres",
        statement="SELECT rolname FROM pg_roles WHERE rolname = 'evil_scs'",
    )
    assert not evil_scs_rows


@pytest.mark.parametrize(
    ("bad_statement", "expected_hint"),
    [
        ("GRANT {role} TO PUBLIC;", "seed_failed"),
        ("GRANT {role} TO other_role;", "seed_failed"),
        ("GRANT {role} TO CURRENT_USER WITH ADMIN OPTION;", "seed_failed"),
        ("GRANT {role} TO CURRENT_USER GRANTED BY postgres;", "seed_failed"),
        ("GRANT {role} TO SESSION_USER;", "seed_failed"),
        ("GRANT {role} TO CURRENT_ROLE;", "seed_failed"),
        ("CREATE SCHEMA app AUTHORIZATION {role};", "Drop OWNER TO, AUTHORIZATION, and ALTER DEFAULT PRIVILEGES FOR ROLE"),
        ("SET ROLE {role};", "The seed runs as its own login; the agent switches to the role at run time"),
        ("ALTER DEFAULT PRIVILEGES FOR ROLE {role} GRANT SELECT ON TABLES TO PUBLIC;", "Drop ALTER DEFAULT PRIVILEGES FOR ROLE"),
        ("CREATE ROLE evil_login LOGIN;", "Only CREATE ROLE <name> [WITH] NOLOGIN"),
        ("CREATE ROLE world_reader NOLOGIN;", "Only CREATE ROLE <name> [WITH] NOLOGIN"),
        ("CREATE ROLE all NOLOGIN;", "seed_failed"),
        ('CREATE ROLE "all" NOLOGIN;', "Only CREATE ROLE <name> [WITH] NOLOGIN"),
        ('CREATE ROLE U&"\\0061ll" NOLOGIN;', "Only CREATE ROLE <name> [WITH] NOLOGIN"),
        ("ALTER ROLE {role} SET session_replication_role = replica;", "seed_failed"),
        ("ALTER ROLE {role} RESET ALL;", "seed_failed"),
        ("ALTER ROLE {role} IN DATABASE postgres SET statement_timeout = '1ms';", "seed_failed"),
        ("DO $$ BEGIN ALTER ROLE {role} SET statement_timeout = '1ms'; END $$;", "seed_failed"),
        ("ALTER ROLE {role} SET statement_timeout = '5s'; CREATE ROLE evil_same_line SUPERUSER;", "seed_failed"),
        ("CREATE ROLE {role} NOLOGIN; CREATE ROLE evil_multi SUPERUSER;", "seed_failed"),
        ("ALTER ROLE all SET statement_timeout = '1ms';", "seed_failed"),
    ],
)
def test_real_pg_refuses_hostile_agent_role_statements_and_hints(
    real_pg_url: str,
    tmp_path: Path,
    bad_statement: str,
    expected_hint: str,
) -> None:
    role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    sql_text = (
        "CREATE TABLE orders (id INT PRIMARY KEY);\n"
        f"CREATE ROLE {role} NOLOGIN;\n"
        f"GRANT SELECT ON orders TO {role};\n"
        f"{bad_statement.format(role=role)}\n"
    )
    try:
        with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
            _run_seed_against_real_pg(real_pg_url, tmp_path, sql_text)
        assert exc_info.value.code == "seed_failed"
        if expected_hint != "seed_failed":
            assert expected_hint in str(exc_info.value)
        cluster_rows = process_runtime._call_sql(
            process_runtime.default_sql_runner,
            stage="baseline",
            process_name="world-db",
            host=host,
            port=port,
            user=creds.username,
            password=creds.password,
            dbname="postgres",
            statement="SELECT setconfig FROM pg_db_role_setting WHERE setrole = 0",
        )
        assert not cluster_rows
    finally:
        for rname in (role, "all", "evil_login", "evil_multi"):
            process_runtime._call_sql(
                process_runtime.default_sql_runner,
                stage="baseline",
                process_name="world-db",
                host=host,
                port=port,
                user=creds.username,
                password=creds.password,
                dbname="postgres",
                statement=f'DROP ROLE IF EXISTS "{rname}"',
            )
