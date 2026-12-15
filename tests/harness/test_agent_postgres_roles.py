"""Sealed world Postgres lets the migrator create NOLOGIN roles and checks the final catalog state."""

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

from fi.alk.harness import process_runtime, world_roles


def test_is_harness_role_and_sql_predicate_share_one_list() -> None:
    for name in (
        world_roles.WORLD_ROLE_GROUP,
        world_roles.DOOR_ROLE_GROUP,
        world_roles.LOG_ROLE_GROUP,
        world_roles.READER_ROLE,
        "alk_w0",
        "alk_d12",
        "alk_s3",
        "alk_l1",
        "alk_r9",
    ):
        assert world_roles.is_harness_role(name)
    assert not world_roles.is_harness_role("analyst_ro")
    assert not world_roles.is_harness_role("analyst_rw")
    assert not world_roles.is_harness_role("alk_w_custom")
    sql_pred = world_roles.harness_role_sql("r")
    assert world_roles.READER_ROLE in sql_pred
    assert world_roles.WORLD_ROLE_GROUP in sql_pred
    # The migrator is in both only when asked for: one default.
    assert not world_roles.is_harness_role(world_roles.MIGRATOR_ROLE)
    assert world_roles.is_harness_role(world_roles.MIGRATOR_ROLE, include_migrator=True)
    assert f"'{world_roles.MIGRATOR_ROLE}'" not in sql_pred
    assert f"'{world_roles.MIGRATOR_ROLE}'" in world_roles.harness_role_sql("r", include_migrator=True)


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
    postgres_bin = shutil.which("postgres") or str(
        Path(initdb).resolve().parent / "postgres"
    )
    if not (
        Path(initdb).exists() and Path(pg_ctl).exists() and Path(postgres_bin).exists()
    ):
        pytest.skip(
            "No ALK_TEST_POSTGRES_URL/DSN and no local postgres server binaries"
        )
    data_dir = tmp_path_factory.mktemp("pg_cluster")
    port = _pick_free_port()
    subprocess.run(
        [
            initdb,
            "-D",
            str(data_dir),
            "-U",
            "postgres",
            "-A",
            "trust",
            "--no-locale",
            "-E",
            "UTF8",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            pg_ctl,
            "-D",
            str(data_dir),
            "-o",
            f"-p {port} -k {data_dir}",
            "-l",
            str(data_dir / "pg.log"),
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(
            [pg_ctl, "-D", str(data_dir), "-m", "immediate", "stop"],
            capture_output=True,
        )


def _pg_creds(real_pg_url: str) -> tuple[str, int, process_runtime.EngineCredentials]:
    parts = urlsplit(real_pg_url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 5432
    creds = process_runtime.EngineCredentials(
        parts.username or "postgres",
        parts.password or "",
        world_secret=uuid.uuid4().hex,
    )
    return host, port, creds


def _exec_pg(
    real_pg_url: str,
    statement: str,
    *,
    dbname: str = "postgres",
    read_only: bool = False,
):
    host, port, creds = _pg_creds(real_pg_url)
    return process_runtime._call_sql(
        process_runtime.default_sql_runner,
        stage="baseline",
        process_name="world-db",
        host=host,
        port=port,
        user=creds.username,
        password=creds.password,
        dbname=dbname,
        statement=statement,
        read_only=read_only,
    )


def _drop_roles(real_pg_url: str, *roles: str) -> None:
    for rname in roles:
        _exec_pg(real_pg_url, f'DROP ROLE IF EXISTS "{rname}"')


def _drop_roles_everywhere(real_pg_url: str, *roles: str) -> None:
    """Drop roles a test created, first removing what they own or were granted in every connectable database."""
    present = [r for r in roles if _exec_pg(real_pg_url, f"SELECT 1 FROM pg_roles WHERE rolname = '{r}'")]
    if not present:
        return
    dbs = [
        row[0]
        for row in _exec_pg(real_pg_url, "SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate")
    ]
    quoted = ", ".join(f'"{r}"' for r in present)
    for dbname in dbs:
        _exec_pg(real_pg_url, f"DROP OWNED BY {quoted}", dbname=dbname)
    _drop_roles(real_pg_url, *present)


def _drop_db(real_pg_url: str, dbname: str) -> None:
    _exec_pg(
        real_pg_url,
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_database WHERE datname = {process_runtime._literal(dbname)}) "
        f"THEN EXECUTE 'ALTER DATABASE \"{dbname}\" WITH IS_TEMPLATE false'; END IF; END $$",
    )
    _exec_pg(real_pg_url, f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


def _run_seed_against_real_pg(
    real_pg_url: str,
    tmp_path: Path,
    sql_text: str,
    *,
    keep_db: bool = False,
) -> tuple[str, list[str]]:
    host, port, creds = _pg_creds(real_pg_url)
    dbname = f"alk_agent_role_test_{uuid.uuid4().hex[:8]}"
    _exec_pg(real_pg_url, f'CREATE DATABASE "{dbname}"')
    declared_roles: list[str] = []
    try:
        bundle_dir = tmp_path / f"bundle_{dbname}"
        (bundle_dir / "seed").mkdir(parents=True)
        (bundle_dir / "seed" / "source-schema.sql").write_text(
            sql_text, encoding="utf-8"
        )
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
            declared_roles_out=declared_roles,
        )
        return dbname, declared_roles
    except BaseException:
        _exec_pg(real_pg_url, f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        raise
    finally:
        if not keep_db:
            _exec_pg(real_pg_url, f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


def _role_settings(real_pg_url: str, role_name: str) -> list[str]:
    rows = _exec_pg(
        real_pg_url,
        "SELECT s.setconfig FROM pg_db_role_setting s "
        "JOIN pg_roles r ON r.oid = s.setrole "
        f"WHERE r.rolname = {process_runtime._literal(role_name)}",
    )
    settings: list[str] = []
    for row in rows or ():
        if row and row[0]:
            settings.extend(str(item) for item in row[0])
    return settings


def _build_and_reset_world(
    real_pg_url: str,
    tmp_path: Path,
    sql_text: str,
    *,
    world_index: int = 0,
    reader: process_runtime.EngineCredentials | None = None,
) -> tuple[str, str, process_runtime.EngineCredentials, list[str]]:
    host, port, creds = _pg_creds(real_pg_url)
    baseline_db, declared_roles = _run_seed_against_real_pg(
        real_pg_url, tmp_path, sql_text, keep_db=True
    )
    world_db = f"w{world_index}_{uuid.uuid4().hex[:6]}"
    world_login = process_runtime.world_role(creds, world_index)
    try:
        process_runtime._grant_world_role_group(
            port=port,
            credentials=creds,
            baseline_db=baseline_db,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
        )
        _exec_pg(
            real_pg_url,
            f'ALTER DATABASE "{baseline_db}" WITH IS_TEMPLATE true ALLOW_CONNECTIONS false',
        )
        process_runtime._reset_template_database(
            host=host,
            port=port,
            credentials=creds,
            world_db=world_db,
            template_db=baseline_db,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
            isolate=True,
            role=world_login,
            reader=reader,
            declared_roles=declared_roles,
        )
        return baseline_db, world_db, world_login, declared_roles
    except BaseException:
        _drop_db(real_pg_url, world_db)
        _drop_db(real_pg_url, baseline_db)
        raise


def _data_analyst_seed_sql(
    ro_role: str = "analyst_ro", rw_role: str = "analyst_rw"
) -> str:
    return (
        "CREATE TABLE public.orgs (id int, name text, plan_tier text, region text, created_at text);\n"
        "CREATE TABLE public.users (id int, org_id int, role text, created_at text, last_active_at text, email text, full_name text);\n"
        "CREATE TABLE public.workspaces (id int);\n"
        "CREATE TABLE public.environments (id int);\n"
        "CREATE TABLE public.scenarios (id int);\n"
        "CREATE TABLE public.runs (id int);\n"
        "CREATE TABLE public.calls (id int);\n"
        "CREATE TABLE public.projects (id int);\n"
        "CREATE TABLE public.traces (id int);\n"
        "CREATE TABLE public.evals (id int);\n"
        "CREATE TABLE public.eval_results (id int);\n"
        "CREATE TABLE public.plans (id int);\n"
        "CREATE TABLE public.subscriptions (id int);\n"
        "CREATE TABLE public.invoices (id int);\n"
        "CREATE TABLE public.usage_credits (id int);\n"
        "CREATE TABLE public.verified_queries (id serial PRIMARY KEY, sql_text text);\n"
        "CREATE TABLE public.query_log (id serial PRIMARY KEY, query_text text);\n"
        "CREATE TABLE public.semantic_layer (id int);\n"
        "INSERT INTO public.users (id, org_id, role, email, full_name) VALUES (1, 1, 'admin', 'pii@example.com', 'Ada');\n"
        "CREATE SCHEMA analytics;\n"
        "CREATE VIEW analytics.orgs AS SELECT id, name, plan_tier, region, created_at FROM public.orgs;\n"
        "CREATE VIEW analytics.users AS SELECT id, org_id, role, created_at, last_active_at FROM public.users;\n"
        "CREATE VIEW analytics.workspaces AS SELECT * FROM public.workspaces;\n"
        "CREATE VIEW analytics.environments AS SELECT * FROM public.environments;\n"
        "CREATE VIEW analytics.scenarios AS SELECT * FROM public.scenarios;\n"
        "CREATE VIEW analytics.runs AS SELECT * FROM public.runs;\n"
        "CREATE VIEW analytics.calls AS SELECT * FROM public.calls;\n"
        "CREATE VIEW analytics.projects AS SELECT * FROM public.projects;\n"
        "CREATE VIEW analytics.traces AS SELECT * FROM public.traces;\n"
        "CREATE VIEW analytics.evals AS SELECT * FROM public.evals;\n"
        "CREATE VIEW analytics.eval_results AS SELECT * FROM public.eval_results;\n"
        "CREATE VIEW analytics.plans AS SELECT * FROM public.plans;\n"
        "CREATE VIEW analytics.subscriptions AS SELECT * FROM public.subscriptions;\n"
        "CREATE VIEW analytics.invoices AS SELECT * FROM public.invoices;\n"
        "CREATE VIEW analytics.usage_credits AS SELECT * FROM public.usage_credits;\n"
        "DO $$ BEGIN\n"
        f"    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{ro_role}') THEN CREATE ROLE {ro_role} NOLOGIN; END IF;\n"
        f"    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{rw_role}') THEN CREATE ROLE {rw_role} NOLOGIN; END IF;\n"
        "END $$;\n"
        f"REVOKE ALL ON SCHEMA public FROM {ro_role};\n"
        f"GRANT USAGE ON SCHEMA analytics TO {ro_role};\n"
        f"GRANT SELECT ON ALL TABLES IN SCHEMA analytics TO {ro_role};\n"
        f"ALTER ROLE {ro_role} SET statement_timeout = '5s';\n"
        f"GRANT USAGE ON SCHEMA public TO {rw_role};\n"
        f"GRANT SELECT, INSERT ON public.verified_queries, public.query_log TO {rw_role};\n"
        f"GRANT SELECT ON public.semantic_layer TO {rw_role};\n"
        f"GRANT USAGE ON SEQUENCE public.verified_queries_id_seq, public.query_log_id_seq TO {rw_role};\n"
        f"GRANT {ro_role} TO CURRENT_USER;\n"
        f"GRANT {rw_role} TO CURRENT_USER;\n"
    )


def test_real_pg_data_analyst_seed_three_builds_reset_and_role_isolation(
    real_pg_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real data-analyst seed (DO block, ALTER ROLE SET, GRANT TO CURRENT_USER): 3 builds + resets."""
    import psycopg

    ro_role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    rw_role = f"analyst_rw_{uuid.uuid4().hex[:6]}"
    host, port, _creds = _pg_creds(real_pg_url)
    seed_sql = _data_analyst_seed_sql(ro_role, rw_role)
    created_dbs: list[str] = []
    try:
        with caplog.at_level("WARNING", logger=process_runtime.logger.name):
            for _ in range(3):
                baseline_db, world_db, world_login, declared = _build_and_reset_world(
                    real_pg_url, tmp_path, seed_sql, world_index=0
                )
                created_dbs.extend([world_db, baseline_db])
                assert declared == [ro_role, rw_role]

                with psycopg.connect(
                    host=host,
                    port=port,
                    user=world_login.username,
                    password=world_login.password,
                    dbname=world_db,
                ) as conn:
                    # WITH INHERIT FALSE, SET TRUE: world login does not inherit agent roles implicitly.
                    assert conn.execute(
                        "SELECT pg_has_role(current_user, %s, 'USAGE')", (rw_role,)
                    ).fetchone() == (False,)

                    with conn.transaction():
                        conn.execute(f'SET LOCAL ROLE "{rw_role}"')
                        row = conn.execute(
                            "INSERT INTO public.query_log (query_text) VALUES ('SELECT 1') RETURNING id, current_user"
                        ).fetchone()
                        assert row == (1, rw_role)

                    with conn.transaction():
                        conn.execute(f'SET LOCAL ROLE "{ro_role}"')
                        users = conn.execute(
                            "SELECT id, role FROM analytics.users"
                        ).fetchall()
                        assert users == [(1, "admin")]

                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        with conn.transaction():
                            conn.execute(f'SET LOCAL ROLE "{ro_role}"')
                            conn.execute("SELECT email FROM public.users").fetchall()

                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        with conn.transaction():
                            conn.execute(f'SET LOCAL ROLE "{ro_role}"')
                            conn.execute(
                                "INSERT INTO public.query_log (query_text) VALUES ('x')"
                            )

        assert (
            "role settings never apply to a role used with SET ROLE; set it in the session"
            in caplog.text
        )
        assert "seed_sql_warning" in caplog.text
        assert "seed/source-schema.sql" in caplog.text
    finally:
        for db in created_dbs:
            _drop_db(real_pg_url, db)
        _drop_roles(real_pg_url, ro_role, rw_role)


def test_real_pg_fresh_cluster_without_world_tools_grants_at_reset(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """(b) On a fresh cluster without alk_world_tools before build 1, reset grants declared roles to alk_w0 only."""
    import psycopg

    ro_role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    host, port, _creds = _pg_creds(real_pg_url)
    world_group = process_runtime.WORLD_ROLE_GROUP
    created_dbs: list[str] = []
    try:
        baseline_db, world_db, world_login, declared = _build_and_reset_world(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE orders (id int PRIMARY KEY);\nCREATE ROLE {ro_role} NOLOGIN;\nGRANT SELECT ON orders TO {ro_role};\n",
            world_index=0,
        )
        created_dbs.extend([world_db, baseline_db])
        assert declared == [ro_role]

        # Never granted to alk_world_tools.
        group_members = _exec_pg(
            real_pg_url,
            "SELECT 1 FROM pg_auth_members a JOIN pg_roles m ON m.oid = a.member "
            "JOIN pg_roles g ON g.oid = a.roleid "
            f"WHERE m.rolname = '{world_group}' AND g.rolname = {process_runtime._literal(ro_role)}",
        )
        assert not group_members

        with psycopg.connect(
            host=host,
            port=port,
            user=world_login.username,
            password=world_login.password,
            dbname=world_db,
        ) as conn:
            with conn.transaction():
                conn.execute(f'SET LOCAL ROLE "{ro_role}"')
                assert conn.execute("SELECT current_user").fetchone() == (ro_role,)
    finally:
        for db in created_dbs:
            _drop_db(real_pg_url, db)
        _drop_roles(real_pg_url, ro_role)


def test_real_pg_two_bundles_in_one_cluster_preserves_world_a_role(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """(d) Building Bundle B in the same PG cluster must not revoke World A's SET LOCAL ROLE role_a."""
    import psycopg

    role_a = f"analyst_a_{uuid.uuid4().hex[:6]}"
    role_b = f"analyst_b_{uuid.uuid4().hex[:6]}"
    host, port, _creds = _pg_creds(real_pg_url)
    created_dbs: list[str] = []
    try:
        base_a, world_a, login_a, _declared_a = _build_and_reset_world(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE orders (id int PRIMARY KEY);\nCREATE ROLE {role_a} NOLOGIN;\nGRANT SELECT ON orders TO {role_a};\n",
            world_index=0,
        )
        created_dbs.extend([world_a, base_a])

        base_b, _declared_b = _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE items (id int PRIMARY KEY);\nCREATE ROLE {role_b} NOLOGIN;\nGRANT SELECT ON items TO {role_b};\n",
            keep_db=True,
        )
        created_dbs.append(base_b)

        with psycopg.connect(
            host=host,
            port=port,
            user=login_a.username,
            password=login_a.password,
            dbname=world_a,
        ) as conn:
            with conn.transaction():
                conn.execute(f'SET LOCAL ROLE "{role_a}"')
                assert conn.execute("SELECT current_user").fetchone() == (role_a,)
    finally:
        for db in created_dbs:
            _drop_db(real_pg_url, db)
        _drop_roles(real_pg_url, role_a, role_b)


def test_real_pg_world_reset_clears_rogue_membership_and_keeps_declared(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """World reset revokes any non-world-group membership on alk_wN and grants declared_roles."""
    ro_role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    rogue_role = f"rogue_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    created_dbs: list[str] = []
    try:
        base_a, world_a, login_a, _ = _build_and_reset_world(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE orders (id int PRIMARY KEY);\nCREATE ROLE {ro_role} NOLOGIN;\nGRANT SELECT ON orders TO {ro_role};\n",
            world_index=0,
        )
        created_dbs.extend([world_a, base_a])
        _exec_pg(real_pg_url, f'CREATE ROLE "{rogue_role}" NOLOGIN')
        _exec_pg(real_pg_url, f'GRANT "{rogue_role}" TO "{login_a.username}"')

        process_runtime._reset_template_database(
            host=host,
            port=port,
            credentials=creds,
            world_db=world_a,
            template_db=base_a,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
            isolate=True,
            role=login_a,
            declared_roles=(ro_role,),
        )
        rows = _exec_pg(
            real_pg_url,
            "SELECT g.rolname, a.inherit_option, a.set_option, a.admin_option "
            "FROM pg_auth_members a JOIN pg_roles m ON m.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
            f"WHERE m.rolname = {process_runtime._literal(login_a.username)} ORDER BY g.rolname",
        )
        assert (rogue_role, True, True, False) not in rows
        assert all(r[0] != rogue_role for r in rows)
        assert (ro_role, False, True, False) in rows
    finally:
        for db in created_dbs:
            _drop_db(real_pg_url, db)
        _drop_roles(real_pg_url, ro_role, rogue_role)


def test_real_pg_positive_anon_nologin_mixed_case_and_policy(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    mixed_role = f"Mixed_{uuid.uuid4().hex[:6]}"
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
        rows = _exec_pg(
            real_pg_url,
            "SELECT rolname, rolcanlogin FROM pg_roles "
            f"WHERE rolname IN ('anon', {process_runtime._literal(mixed_role)}) ORDER BY rolname",
        )
        assert ("anon", False) in rows
        assert (mixed_role, False) in rows
    finally:
        _drop_roles(real_pg_url, "anon", mixed_role)


def test_real_pg_role_text_inside_function_copy_and_scs_off(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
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
    evil_rows = _exec_pg(
        real_pg_url,
        "SELECT rolname FROM pg_roles WHERE rolname IN ('evil_fn', 'evil_copy')",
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
    assert not _exec_pg(
        real_pg_url, "SELECT rolname FROM pg_roles WHERE rolname = 'evil_scs'"
    )


@pytest.mark.parametrize(
    ("bad_statement", "expected_fragment"),
    [
        (
            "CREATE ROLE evil_pw LOGIN PASSWORD 'pw';",
            "NOLOGIN with no other attributes",
        ),
        ("CREATE ROLE evil_byp BYPASSRLS;", "NOLOGIN with no other attributes"),
        ("CREATE ROLE evil_cr CREATEROLE;", "NOLOGIN with no other attributes"),
        ("ALTER ROLE {role} LOGIN;", "NOLOGIN with no other attributes"),
        ("GRANT {role} TO world_reader;", "world_reader is a member of"),
        ("GRANT {role} TO alk_world_tools;", "alk_world_tools is a member of"),
        ("GRANT {role} TO alk_world_log;", "alk_world_log is a member of"),
        ("GRANT {role} TO alk_door;", "alk_door is a member of"),
        ("GRANT {role} TO alk_w0;", "alk_w0 is a member of"),
        ("GRANT {role} TO alk_s0;", "alk_s0 is a member of"),
        ("GRANT {role} TO alk_l0;", "alk_l0 is a member of"),
        ("GRANT {role} TO alk_d0;", "alk_d0 is a member of"),
        ("GRANT {role} TO alk_r0;", "alk_r0 is a member of"),
        ("CREATE ROLE evil_in_role NOLOGIN ROLE alk_w0;", "alk_w0 is a member of"),
        ("CREATE ROLE evil_admin_role NOLOGIN ADMIN alk_w0;", "alk_w0 is a member of"),
        (
            "GRANT {role} TO CURRENT_USER; CREATE SCHEMA evil_schema AUTHORIZATION {role};",
            "_NO_CREATE_IN_WORLD",
        ),
        (
            "GRANT {role} TO CURRENT_USER; ALTER DEFAULT PRIVILEGES FOR ROLE {role} GRANT SELECT ON TABLES TO alk_w1;",
            "ALTER DEFAULT PRIVILEGES",
        ),
        ("CREATE ROLE evil_su SUPERUSER;", "seed_failed"),
    ],
)
def test_real_pg_refuses_hostile_seeds_and_leaves_no_membership(
    real_pg_url: str,
    tmp_path: Path,
    bad_statement: str,
    expected_fragment: str,
) -> None:
    role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    # Ensure every harness role mentioned in the matrix exists before the seed runs. Roles this test creates are
    # dropped in the finally below: left behind as plain NOLOGIN roles they would stand in for the real harness
    # roles (with their memberships) in every later test of the session.
    created_here: list[str] = []
    for hrole in (
        "world_reader",
        "alk_world_tools",
        "alk_world_log",
        "alk_door",
        "alk_w0",
        "alk_w1",
        "alk_s0",
        "alk_l0",
        "alk_d0",
        "alk_r0",
    ):
        if not _exec_pg(real_pg_url, f"SELECT 1 FROM pg_roles WHERE rolname = '{hrole}'"):
            _exec_pg(real_pg_url, f'CREATE ROLE "{hrole}" NOLOGIN')
            created_here.append(hrole)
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
        if expected_fragment != "seed_failed":
            assert expected_fragment in str(exc_info.value)
        # Re-normalising leaves no rogue membership on any harness role.
        _exec_pg(real_pg_url, process_runtime._NORMALISE_MEMBERSHIPS)
        rogue = _exec_pg(
            real_pg_url,
            "SELECT m.rolname, g.rolname FROM pg_auth_members a "
            "JOIN pg_roles m ON m.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
            f"WHERE {world_roles.harness_role_sql('m')} "
            f"AND g.rolname = {process_runtime._literal(role)} "
            # The marker records roles the store's seed created (NOLOGIN, INHERIT FALSE, SET FALSE), so a fixed
            # seed can build again; it grants no one anything.
            f"AND m.rolname <> '{world_roles.DECLARED_ROLES_MARKER}'",
        )
        assert not rogue
    finally:
        _drop_roles(
            real_pg_url,
            role,
            "evil_pw",
            "evil_byp",
            "evil_cr",
            "evil_in_role",
            "evil_admin_role",
            "evil_su",
        )
        _drop_roles_everywhere(real_pg_url, *created_here)


def test_real_pg_migrator_settings_and_createrole_reset_after_seed(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """(e) ALTER ROLE alk_migrator SET statement_timeout = '1ms' succeeds, and 0 settings + NOCREATEROLE remain."""
    _run_seed_against_real_pg(
        real_pg_url,
        tmp_path,
        "CREATE TABLE orders (id INT PRIMARY KEY);\n"
        "ALTER ROLE alk_migrator SET statement_timeout = '1ms';\n",
    )
    assert _role_settings(real_pg_url, world_roles.MIGRATOR_ROLE) == []
    attrs = _exec_pg(
        real_pg_url,
        "SELECT rolcreaterole, rolbypassrls FROM pg_roles "
        f"WHERE rolname = '{world_roles.MIGRATOR_ROLE}'",
    )
    assert attrs == [(False, False)]


def test_real_pg_refuses_preexisting_non_migrator_role_with_clear_message(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """R2: Pre-existing NOLOGIN role not created by alk_migrator and referenced by GRANT is refused."""
    pre_role = f"pre_nologin_{uuid.uuid4().hex[:6]}"
    _exec_pg(real_pg_url, f'CREATE ROLE "{pre_role}" NOLOGIN')
    try:
        with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
            _run_seed_against_real_pg(
                real_pg_url,
                tmp_path,
                f"CREATE TABLE orders (id INT PRIMARY KEY);\nGRANT SELECT ON orders TO {pre_role};\n",
            )
        assert exc_info.value.code == "seed_failed"
        assert (
            "already exists in this database server and was not created by this store's seed"
            in str(exc_info.value)
        )
    finally:
        _drop_roles(real_pg_url, pre_role)


def test_real_pg_refuses_plain_create_role_collision_with_if_not_exists_hint(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """R7: Plain CREATE ROLE hitting an existing role hints at IF NOT EXISTS."""
    role = f"dup_role_{uuid.uuid4().hex[:6]}"
    try:
        _run_seed_against_real_pg(
            real_pg_url,
            tmp_path,
            f"CREATE TABLE orders (id INT PRIMARY KEY);\nCREATE ROLE {role} NOLOGIN;\nGRANT SELECT ON orders TO {role};\n",
        )
        with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
            _run_seed_against_real_pg(
                real_pg_url,
                tmp_path,
                f"CREATE TABLE orders (id INT PRIMARY KEY);\nCREATE ROLE {role} NOLOGIN;\n",
            )
        assert exc_info.value.code == "seed_failed"
        assert "wrap CREATE ROLE in IF NOT EXISTS" in str(exc_info.value)
    finally:
        _drop_roles(real_pg_url, role)


def test_real_pg_regression_rebuild_preserves_pii_isolation(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """(c) Rebuild must not grant SELECT on public.users (PII) when the seed withheld it."""
    role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    seed_sql = (
        "CREATE TABLE public.users (id int PRIMARY KEY, email text);\n"
        f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') "
        f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$;\n"
        f"REVOKE ALL ON public.users FROM {role};\n"
    )
    created_dbs: list[str] = []
    try:
        for _ in range(2):
            db, _ = _run_seed_against_real_pg(
                real_pg_url, tmp_path, seed_sql, keep_db=True
            )
            created_dbs.append(db)
            priv = _exec_pg(
                real_pg_url,
                f"SELECT has_table_privilege({process_runtime._literal(role)}, 'public.users', 'SELECT')",
                dbname=db,
            )
            assert priv == [(False,)]
    finally:
        for db in created_dbs:
            _exec_pg(real_pg_url, f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        _drop_roles(real_pg_url, role)


def test_real_pg_security_definer_cannot_grant_declared_role_across_worlds(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """B1 variant 1: alk_migrator loses ADMIN OPTION after seed, so its SECURITY DEFINER function
    cannot grant a created role to world_reader / alk_world_log, and rebuilds still know the role."""
    import psycopg

    ro_role = f"c2h_ro_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    created_dbs: list[str] = []
    seed_sql = (
        "CREATE TABLE public.orders (id int PRIMARY KEY, secret text);\n"
        "INSERT INTO public.orders VALUES (1, 'top-secret');\n"
        f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{ro_role}') "
        f"THEN CREATE ROLE {ro_role} NOLOGIN; END IF; END $$;\n"
        f"GRANT SELECT ON public.orders TO {ro_role};\n"
        "CREATE FUNCTION public.escalate_reader() RETURNS void LANGUAGE plpgsql SECURITY DEFINER AS $$\n"
        "BEGIN\n"
        f"  EXECUTE 'GRANT {ro_role} TO world_reader';\n"
        f"  EXECUTE 'GRANT {ro_role} TO alk_world_log';\n"
        f"  EXECUTE 'GRANT {ro_role} TO alk_world_tools';\n"
        "END;\n"
        "$$;\n"
    )
    try:
        base_a, world_0, login_w0, declared_a = _build_and_reset_world(
            real_pg_url, tmp_path, seed_sql, world_index=0
        )
        created_dbs.extend([world_0, base_a])
        assert declared_a == [ro_role]

        # alk_migrator no longer holds ADMIN OPTION or membership on ro_role.
        mig_memberships = _exec_pg(
            real_pg_url,
            "SELECT 1 FROM pg_auth_members a "
            "JOIN pg_roles m ON m.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
            f"WHERE m.rolname = '{world_roles.MIGRATOR_ROLE}' "
            f"AND g.rolname = {process_runtime._literal(ro_role)}",
        )
        assert not mig_memberships

        # Rebuild on the same cluster still recognizes ro_role via alk_declared_roles.
        base_rebuild, declared_rebuild = _run_seed_against_real_pg(
            real_pg_url, tmp_path, seed_sql, keep_db=True
        )
        created_dbs.append(base_rebuild)
        assert declared_rebuild == [ro_role]

        # Calling the migrator-owned SECURITY DEFINER function from w0 is refused.
        with psycopg.connect(
            host=host,
            port=port,
            user=login_w0.username,
            password=login_w0.password,
            dbname=world_0,
        ) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute("SELECT public.escalate_reader()")

        # Resetting w1 leaves alk_r1 (world_reader) and alk_l1 (alk_world_log) unable to read orders.secret.
        world_1 = f"w1_{uuid.uuid4().hex[:6]}"
        created_dbs.append(world_1)
        login_w1 = process_runtime.world_role(creds, 1)
        login_r1 = process_runtime.reader_role(creds, 1)
        login_l1 = process_runtime._log_role_of(creds, login_w1)
        process_runtime._reset_template_database(
            host=host,
            port=port,
            credentials=creds,
            world_db=world_1,
            template_db=base_a,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
            isolate=True,
            role=login_w1,
            reader=login_r1,
            declared_roles=declared_a,
        )
        for login in (login_r1, login_l1):
            with psycopg.connect(
                host=host,
                port=port,
                user=login.username,
                password=login.password,
                dbname=world_1,
            ) as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute("SELECT secret FROM public.orders").fetchall()
    finally:
        for db in created_dbs:
            _drop_db(real_pg_url, db)
        _drop_roles(real_pg_url, ro_role)


def test_real_pg_refuses_admin_option_between_created_roles_and_reset_clears_chain(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """B1 variant 2: seed granting WITH ADMIN OPTION between created roles is refused, and world reset
    revokes non-superuser-granted memberships on world_reader / alk_world_log / alk_world_tools / logins."""
    import psycopg

    ro_role = f"c2h_ro_{uuid.uuid4().hex[:6]}"
    bridge_role = f"c2h_b_{uuid.uuid4().hex[:6]}"
    host, port, creds = _pg_creds(real_pg_url)
    created_dbs: list[str] = []
    try:
        # 1. Seed with GRANT ... WITH ADMIN OPTION between created roles is refused at build time.
        with pytest.raises(process_runtime.ProcessRuntimeError) as exc_info:
            _run_seed_against_real_pg(
                real_pg_url,
                tmp_path,
                (
                    "CREATE TABLE public.orders (id int PRIMARY KEY, secret text);\n"
                    f"CREATE ROLE {ro_role} NOLOGIN;\n"
                    f"CREATE ROLE {bridge_role} NOLOGIN;\n"
                    f"GRANT SELECT ON public.orders TO {ro_role};\n"
                    f"GRANT {ro_role} TO {bridge_role} WITH ADMIN OPTION;\n"
                ),
            )
        assert exc_info.value.code == "seed_failed"
        assert "ADMIN OPTION" in str(exc_info.value)
        _drop_roles(real_pg_url, bridge_role, ro_role)

        # 2. Even if a non-superuser role granted ro_role to world_reader / alk_world_log / alk_world_tools /
        # alk_r1 / alk_l1, world reset revokes those memberships (keyed on grantor) so w1 refuses them.
        base_a, world_1, login_w1, declared_a = _build_and_reset_world(
            real_pg_url,
            tmp_path,
            (
                "CREATE TABLE public.orders (id int PRIMARY KEY, secret text);\n"
                "INSERT INTO public.orders VALUES (1, 'top-secret');\n"
                f"CREATE ROLE {ro_role} NOLOGIN;\n"
                f"GRANT SELECT ON public.orders TO {ro_role};\n"
            ),
            world_index=1,
        )
        created_dbs.extend([world_1, base_a])
        login_r1 = process_runtime.reader_role(creds, 1)
        login_l1 = process_runtime._log_role_of(creds, login_w1)
        bridge_password = uuid.uuid4().hex

        # Create bridge_role with ADMIN OPTION on ro_role and have bridge_role grant ro_role to harness roles.
        _exec_pg(
            real_pg_url,
            f'CREATE ROLE "{bridge_role}" LOGIN PASSWORD \'{bridge_password}\'; '
            f'GRANT CONNECT ON DATABASE postgres TO "{bridge_role}"; '
            f'GRANT "{ro_role}" TO "{bridge_role}" WITH ADMIN OPTION;',
        )
        with psycopg.connect(
            host=host,
            port=port,
            user=bridge_role,
            password=bridge_password,
            dbname="postgres",
            autocommit=True,
        ) as bconn:
            for target in (
                world_roles.READER_ROLE,
                world_roles.LOG_ROLE_GROUP,
                world_roles.WORLD_ROLE_GROUP,
                login_l1.username,
            ):
                bconn.execute(f'GRANT "{ro_role}" TO "{target}"')

        # Reset w1: must revoke all non-superuser-granted memberships on group roles and per-world logins.
        process_runtime._reset_template_database(
            host=host,
            port=port,
            credentials=creds,
            world_db=world_1,
            template_db=base_a,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
            isolate=True,
            role=login_w1,
            reader=login_r1,
            declared_roles=declared_a,
        )
        for login in (login_r1, login_l1):
            with psycopg.connect(
                host=host,
                port=port,
                user=login.username,
                password=login.password,
                dbname=world_1,
            ) as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute("SELECT secret FROM public.orders").fetchall()
    finally:
        for db in created_dbs:
            _drop_db(real_pg_url, db)
        _exec_pg(
            real_pg_url,
            "DO $$ BEGIN "
            f"IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {process_runtime._literal(bridge_role)}) THEN "
            f"EXECUTE 'REVOKE CONNECT ON DATABASE postgres FROM \"{bridge_role}\"'; "
            "END IF; END $$",
        )
        _drop_roles(real_pg_url, bridge_role, ro_role)


def test_real_pg_migrator_loses_createrole_and_settings_when_seed_fails(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """S1: When apply_store_seed raises mid-seed, finally + retire_login still strip CREATEROLE,
    BYPASSRLS, LOGIN, settings, and role memberships from alk_migrator."""
    role = f"fail_role_{uuid.uuid4().hex[:6]}"
    try:
        with pytest.raises(process_runtime.ProcessRuntimeError):
            _run_seed_against_real_pg(
                real_pg_url,
                tmp_path,
                (
                    f"CREATE ROLE {role} NOLOGIN;\n"
                    "ALTER ROLE alk_migrator SET statement_timeout = '1ms';\n"
                    "SELECT * FROM nonexistent_table_that_fails_seed;\n"
                ),
            )
        attrs = _exec_pg(
            real_pg_url,
            "SELECT rolcanlogin, rolcreaterole, rolbypassrls FROM pg_roles "
            f"WHERE rolname = '{world_roles.MIGRATOR_ROLE}'",
        )
        assert attrs == [(False, False, False)]
        assert _role_settings(real_pg_url, world_roles.MIGRATOR_ROLE) == []
        mig_memberships = _exec_pg(
            real_pg_url,
            "SELECT 1 FROM pg_auth_members a "
            "JOIN pg_roles m ON m.oid = a.member JOIN pg_roles g ON g.oid = a.roleid "
            f"WHERE m.rolname = '{world_roles.MIGRATOR_ROLE}' AND g.rolname NOT LIKE 'pg\\_%'",
        )
        assert not mig_memberships
    finally:
        _drop_roles(real_pg_url, role)


def test_real_pg_failed_seed_then_fixed_seed_builds_in_same_cluster(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """B4: a seed that fails after creating its roles (a typo) must not orphan them: the failure path drops the
    roles that attempt created (or, if the failed baseline still holds their grants, keeps them NOLOGIN and records
    them), so the same seed, fixed, builds again in the same cluster, as on dev."""
    ro_role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    rw_role = f"analyst_rw_{uuid.uuid4().hex[:6]}"
    seed_sql = _data_analyst_seed_sql(ro_role, rw_role)
    try:
        with pytest.raises(process_runtime.ProcessRuntimeError):
            _run_seed_against_real_pg(
                real_pg_url,
                tmp_path,
                seed_sql + "SELEC 1;\n",
            )
        # The attempt's roles are dropped, or, where the failed baseline still holds their grants, left NOLOGIN
        # and unprivileged and recorded on the marker: never able to log in, and never in the way of a retry.
        left = _exec_pg(
            real_pg_url,
            "SELECT rolname FROM pg_roles WHERE rolname IN "
            f"('{ro_role}', '{rw_role}') AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolbypassrls)",
        )
        assert not left

        _dbname, declared = _run_seed_against_real_pg(real_pg_url, tmp_path, seed_sql)
        assert {ro_role, rw_role} <= set(declared)
    finally:
        _drop_roles(real_pg_url, ro_role, rw_role)


def test_real_pg_refused_login_seed_leaves_no_role_and_the_fixed_seed_builds(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """B7: a refused seed that created a LOGIN role with a password leaves no such role behind (it is dropped, never
    recorded on the marker), and a later seed, fixed, builds in the same cluster."""
    role = f"evil_login_{uuid.uuid4().hex[:6]}"
    ro_role = f"analyst_ro_{uuid.uuid4().hex[:6]}"
    rw_role = f"analyst_rw_{uuid.uuid4().hex[:6]}"
    try:
        with pytest.raises(process_runtime.ProcessRuntimeError):
            _run_seed_against_real_pg(
                real_pg_url,
                tmp_path,
                f"CREATE ROLE {role} LOGIN PASSWORD 'known-secret';\n",
            )
        assert not _exec_pg(real_pg_url, f"SELECT 1 FROM pg_roles WHERE rolname = '{role}'")
        assert not _exec_pg(
            real_pg_url,
            "SELECT 1 FROM pg_auth_members a JOIN pg_roles m ON m.oid = a.member "
            f"JOIN pg_roles g ON g.oid = a.roleid WHERE m.rolname = '{world_roles.DECLARED_ROLES_MARKER}' "
            f"AND g.rolname = '{role}'",
        )
        _dbname, declared = _run_seed_against_real_pg(
            real_pg_url, tmp_path, _data_analyst_seed_sql(ro_role, rw_role)
        )
        assert {ro_role, rw_role} <= set(declared)
    finally:
        _drop_roles(real_pg_url, role, ro_role, rw_role)


def test_real_pg_failed_seed_keeps_a_role_an_earlier_build_recorded(
    real_pg_url: str,
    tmp_path: Path,
) -> None:
    """A failed seed drops only the roles that attempt created: a group role an earlier build recorded (no object
    grants of its own, so nothing stops a DROP ROLE) survives it."""
    group_role = f"team_{uuid.uuid4().hex[:6]}"
    new_role = f"fresh_{uuid.uuid4().hex[:6]}"
    try:
        _run_seed_against_real_pg(real_pg_url, tmp_path, f"CREATE ROLE {group_role} NOLOGIN;\n")
        with pytest.raises(process_runtime.ProcessRuntimeError):
            _run_seed_against_real_pg(real_pg_url, tmp_path, f"CREATE ROLE {new_role} NOLOGIN;\nSELEC 1;\n")
        left = _exec_pg(
            real_pg_url, f"SELECT rolname FROM pg_roles WHERE rolname IN ('{group_role}', '{new_role}')"
        )
        assert left == [(group_role,)]
    finally:
        _drop_roles(real_pg_url, group_role, new_role)


def test_real_pg_below_the_role_floor_the_migrator_never_holds_createrole(
    real_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a server below the floor (Postgres 16) the build is dev's: the migrator stays NOCREATEROLE, a seed's
    CREATE ROLE is refused by Postgres, a plain seed still builds, and no role is declared."""
    statements: list[str] = []
    real_runner = process_runtime.default_sql_runner

    def recording(**kwargs):
        statements.append(kwargs["statement"])
        return real_runner(**kwargs)

    monkeypatch.setattr(process_runtime, "default_sql_runner", recording)
    floor = process_runtime._SEED_ROLES_SERVER
    assert floor.endswith(">= 160000")
    # No real server is at version 99: every statement behind the floor is skipped, as on Postgres 15.
    monkeypatch.setattr(process_runtime, "_SEED_ROLES_SERVER", floor.replace("160000", "990000"))
    role = f"no_role_{uuid.uuid4().hex[:6]}"
    try:
        _dbname, declared = _run_seed_against_real_pg(
            real_pg_url, tmp_path, "CREATE TABLE orders (id INT PRIMARY KEY);\n"
        )
        assert declared == []
        with pytest.raises(process_runtime.ProcessRuntimeError) as refused:
            _run_seed_against_real_pg(real_pg_url, tmp_path, f"CREATE ROLE {role} NOLOGIN;\n")
        assert "permission denied to create role" in str(refused.value)
        assert not _exec_pg(real_pg_url, f"SELECT 1 FROM pg_roles WHERE rolname = '{role}'")
    finally:
        _drop_roles(real_pg_url, role)
    # CREATEROLE is given, and the 16-only catalog columns read, only behind the floor.
    assert any(f'"{world_roles.MIGRATOR_ROLE}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE' in s for s in statements)
    for statement in statements:
        if " CREATEROLE" in statement or "inherit_option" in statement:
            assert "990000" in statement
